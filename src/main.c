/**
 * ============================================================================
 *  Práctica 1 — Optimización Energética en Wi-Fi 6 mediante TWT
 * ============================================================================
 *
 *  Placa    : ESP32-C6-DevKitM-1
 *  Framework: ESP-IDF (via PlatformIO)
 *
 *  Funcionalidad:
 *    1. Conexión a un AP Wi-Fi 6 (802.11ax)
 *    2. Tres modos de energía seleccionables por GPIO:
 *         - ACTIVO      (GPIO4=0, GPIO5=0)
 *         - MODEM-SLEEP (GPIO4=1, GPIO5=0)
 *         - TWT         (GPIO4=0, GPIO5=1)
 *    3. Envío periódico de telemetría JSON por UDP
 *    4. Respuesta a ICMP ping para medir RTT
 *
 *  Notas:
 *    - Para TWT se negocia un flujo Individual TWT con el AP:
 *        Wake Interval ≈ 5 s, Wake Duration ≈ 20 ms
 *    - Medir corriente con resistencia shunt (1-10 Ω) en serie con VCC
 *      o multímetro en modo mA en serie.
 * ============================================================================
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/time.h>
#include <time.h>

#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "freertos/task.h"

#include "esp_event.h"
#include "esp_log.h"
#include "esp_pm.h"
#include "esp_sleep.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "nvs_flash.h"

#include "lwip/err.h"
#include "lwip/netdb.h"
#include "lwip/sockets.h"
#include "lwip/sys.h"

#include "driver/gpio.h"

/* ---- Wi-Fi 6 / TWT headers ---- */
#include "esp_wifi_he.h"

/* ============================================================================
 *  Configuración (valores por defecto — se sobreescriben con menuconfig)
 * ============================================================================
 */
#ifndef CONFIG_WIFI_SSID
#define CONFIG_WIFI_SSID "WiFi6_Lab"
#endif
#ifndef CONFIG_WIFI_PASSWORD
#define CONFIG_WIFI_PASSWORD "123"
#endif
#ifndef CONFIG_UDP_SERVER_IP
#define CONFIG_UDP_SERVER_IP "192.168.1.100"
#endif
#ifndef CONFIG_UDP_SERVER_PORT
#define CONFIG_UDP_SERVER_PORT 5005
#endif
#ifndef CONFIG_GPIO_MODE_PIN_0
#define CONFIG_GPIO_MODE_PIN_0 4
#endif
#ifndef CONFIG_GPIO_MODE_PIN_1
#define CONFIG_GPIO_MODE_PIN_1 5
#endif
#ifndef CONFIG_TELEMETRY_INTERVAL_MS
#define CONFIG_TELEMETRY_INTERVAL_MS 5000
#endif

/* ---- Tags de log ---- */
static const char *TAG = "TWT_MAIN";
static const char *TAG_WIFI = "WIFI";
static const char *TAG_TWT = "TWT";
static const char *TAG_UDP = "UDP";
static const char *TAG_MODE = "MODE";

/* ---- Eventos Wi-Fi ---- */
static EventGroupHandle_t s_wifi_event_group;
#define WIFI_CONNECTED_BIT BIT0
#define WIFI_FAIL_BIT BIT1

/* ---- Estado global ---- */
typedef enum {
  POWER_MODE_ACTIVE = 0,
  POWER_MODE_MODEM_SLEEP,
  POWER_MODE_TWT,
} power_mode_t;

static volatile power_mode_t current_mode = POWER_MODE_ACTIVE;
static volatile bool twt_active = false;
static volatile bool wifi_connected = false;
static int s_retry_num = 0;
#define MAX_RETRY 10

static uint32_t telemetry_seq = 0;

/* ============================================================================
 *  Prototipos
 * ============================================================================
 */
static void wifi_init_sta(void);
static void gpio_mode_init(void);
static power_mode_t gpio_read_mode(void);
static void apply_power_mode(power_mode_t mode);
static void twt_setup(void);
static void twt_teardown(void);
static void send_telemetry_udp(void);
static void mode_check_task(void *pvParameters);
static void telemetry_task(void *pvParameters);

/* ============================================================================
 *  Manejadores de eventos Wi-Fi
 * ============================================================================
 */
static void wifi_event_handler(void *arg, esp_event_base_t event_base,
                               int32_t event_id, void *event_data) {
  if (event_base == WIFI_EVENT) {
    switch (event_id) {
    case WIFI_EVENT_STA_START:
      ESP_LOGI(TAG_WIFI, "STA iniciada, conectando...");
      esp_wifi_connect();
      break;

    case WIFI_EVENT_STA_DISCONNECTED:
      wifi_connected = false;
      if (s_retry_num < MAX_RETRY) {
        esp_wifi_connect();
        s_retry_num++;
        ESP_LOGW(TAG_WIFI, "Reintento %d/%d", s_retry_num, MAX_RETRY);
      } else {
        xEventGroupSetBits(s_wifi_event_group, WIFI_FAIL_BIT);
        ESP_LOGE(TAG_WIFI, "Conexión fallida tras %d intentos", MAX_RETRY);
      }
      break;

    /* ---- Eventos iTWT ---- */
    case WIFI_EVENT_ITWT_SETUP: {
      wifi_event_sta_itwt_setup_t *setup =
          (wifi_event_sta_itwt_setup_t *)event_data;
      if (setup->status == 0) {
        ESP_LOGI(TAG_TWT, "✅ iTWT SETUP aceptado — flow_id=%d",
                 setup->config.flow_id);
        twt_active = true;
      } else {
        ESP_LOGW(TAG_TWT, "❌ iTWT SETUP rechazado — status=%d", setup->status);
        twt_active = false;
      }
      break;
    }

    case WIFI_EVENT_ITWT_TEARDOWN: {
      wifi_event_sta_itwt_teardown_t *td =
          (wifi_event_sta_itwt_teardown_t *)event_data;
      ESP_LOGI(TAG_TWT, "iTWT TEARDOWN — flow_id=%d", td->flow_id);
      twt_active = false;
      break;
    }

    case WIFI_EVENT_ITWT_SUSPEND: {
      ESP_LOGI(TAG_TWT, "iTWT SUSPEND");
      break;
    }

    default:
      break;
    }
  } else if (event_base == IP_EVENT && event_id == IP_EVENT_STA_GOT_IP) {
    ip_event_got_ip_t *event = (ip_event_got_ip_t *)event_data;
    ESP_LOGI(TAG_WIFI, "🌐 IP obtenida: " IPSTR, IP2STR(&event->ip_info.ip));
    s_retry_num = 0;
    wifi_connected = true;
    xEventGroupSetBits(s_wifi_event_group, WIFI_CONNECTED_BIT);
  }
}

/* ============================================================================
 *  Inicialización Wi-Fi STA (802.11ax / Wi-Fi 6)
 * ============================================================================
 */
static void wifi_init_sta(void) {
  s_wifi_event_group = xEventGroupCreate();

  ESP_ERROR_CHECK(esp_netif_init());
  ESP_ERROR_CHECK(esp_event_loop_create_default());
  esp_netif_create_default_wifi_sta();

  wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
  ESP_ERROR_CHECK(esp_wifi_init(&cfg));

  /* Registrar handlers de eventos */
  ESP_ERROR_CHECK(esp_event_handler_instance_register(
      WIFI_EVENT, ESP_EVENT_ANY_ID, &wifi_event_handler, NULL, NULL));
  ESP_ERROR_CHECK(esp_event_handler_instance_register(
      IP_EVENT, IP_EVENT_STA_GOT_IP, &wifi_event_handler, NULL, NULL));

  /* Configuración STA */
  wifi_config_t wifi_config = {
      .sta =
          {
              .ssid = CONFIG_WIFI_SSID,
              .password = CONFIG_WIFI_PASSWORD,
              .threshold.authmode = WIFI_AUTH_WPA2_PSK,
              .sae_pwe_h2e = WPA3_SAE_PWE_BOTH,
          },
  };

  ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
  ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &wifi_config));

  /* Habilitar protocolo 802.11ax (Wi-Fi 6) */
  ESP_ERROR_CHECK(esp_wifi_set_protocol(
      WIFI_IF_STA, WIFI_PROTOCOL_11B | WIFI_PROTOCOL_11G | WIFI_PROTOCOL_11N |
                       WIFI_PROTOCOL_11AX));

  ESP_ERROR_CHECK(esp_wifi_start());
  ESP_LOGI(TAG_WIFI, "Wi-Fi STA inicializada (802.11ax habilitado)");

  /* Esperar conexión */
  EventBits_t bits = xEventGroupWaitBits(s_wifi_event_group,
                                         WIFI_CONNECTED_BIT | WIFI_FAIL_BIT,
                                         pdFALSE, pdFALSE, portMAX_DELAY);

  if (bits & WIFI_CONNECTED_BIT) {
    ESP_LOGI(TAG_WIFI, "✅ Conectado al AP: %s", CONFIG_WIFI_SSID);
  } else {
    ESP_LOGE(TAG_WIFI, "❌ Fallo al conectar al AP");
  }
}

/* ============================================================================
 *  GPIO — Selección de modo de energía
 *
 *  GPIO4 (PIN_0)  GPIO5 (PIN_1)   Modo
 *  ─────────────  ─────────────   ─────────────
 *       0              0          ACTIVO
 *       1              0          MODEM-SLEEP
 *       0              1          TWT
 *       1              1          (reservado → ACTIVO)
 * ============================================================================
 */
static void gpio_mode_init(void) {
  gpio_config_t io_conf = {
      .pin_bit_mask =
          (1ULL << CONFIG_GPIO_MODE_PIN_0) | (1ULL << CONFIG_GPIO_MODE_PIN_1),
      .mode = GPIO_MODE_INPUT,
      .pull_up_en = GPIO_PULLUP_DISABLE,
      .pull_down_en =
          GPIO_PULLDOWN_ENABLE, /* Pull-down: nivel bajo por defecto */
      .intr_type = GPIO_INTR_DISABLE,
  };
  ESP_ERROR_CHECK(gpio_config(&io_conf));
  ESP_LOGI(TAG_MODE, "GPIOs de selección de modo configurados (GPIO%d, GPIO%d)",
           CONFIG_GPIO_MODE_PIN_0, CONFIG_GPIO_MODE_PIN_1);
}

static power_mode_t gpio_read_mode(void) {
  int bit0 = gpio_get_level(CONFIG_GPIO_MODE_PIN_0);
  int bit1 = gpio_get_level(CONFIG_GPIO_MODE_PIN_1);

  if (bit0 == 0 && bit1 == 0)
    return POWER_MODE_ACTIVE;
  if (bit0 == 1 && bit1 == 0)
    return POWER_MODE_MODEM_SLEEP;
  if (bit0 == 0 && bit1 == 1)
    return POWER_MODE_TWT;

  return POWER_MODE_ACTIVE; /* fallback */
}

/* ============================================================================
 *  iTWT — Setup y Teardown
 *
 *  Parámetros para despertar cada ~5 s durante ~20 ms:
 *    wake_invl = mantissa × 2^exponent  (µs)
 *    76 × 2^16 = 76 × 65536 = 4,980,736 µs ≈ 4.98 s
 *
 *    min_wake_dura = 78 × 256 µs = 19,968 µs ≈ 20 ms
 * ============================================================================
 */
static void twt_setup(void) {
  if (twt_active) {
    ESP_LOGW(TAG_TWT, "TWT ya activo, omitiendo setup");
    return;
  }

  wifi_twt_setup_config_t twt_cfg = {
      .setup_cmd = TWT_REQUEST,
      .flow_id = 0,
      .twt_id = 1,
      .flow_type = 0,          /* 0 = Announced TWT */
      .trigger = 1,            /* 1 = Trigger-enabled  */
      .wake_invl_expn = 16,    /* Exponent = 16 → 2^16 = 65536 */
      .wake_invl_mant = 76,    /* 76 × 65536 = 4,980,736 µs ≈ 5 s */
      .wake_duration_unit = 0, /* 0 = unidades de 256 µs */
      .min_wake_dura = 78,     /* 78 × 256 = 19,968 µs ≈ 20 ms */
      .timeout_time_ms = 5000,
  };

  ESP_LOGI(TAG_TWT,
           "Solicitando iTWT: wake_interval≈%.2f s, wake_duration≈%.1f ms",
           (twt_cfg.wake_invl_mant * (1 << twt_cfg.wake_invl_expn)) / 1e6,
           (twt_cfg.min_wake_dura * 256.0) / 1000.0);

  esp_err_t err = esp_wifi_sta_itwt_setup(&twt_cfg);
  if (err != ESP_OK) {
    ESP_LOGE(TAG_TWT, "Error enviando iTWT setup: %s", esp_err_to_name(err));
  }
}

static void twt_teardown(void) {
  if (!twt_active)
    return;

  esp_err_t err = esp_wifi_sta_itwt_teardown(0); /* flow_id = 0 */
  if (err == ESP_OK) {
    ESP_LOGI(TAG_TWT, "iTWT teardown enviado");
    twt_active = false;
  } else {
    ESP_LOGE(TAG_TWT, "Error en iTWT teardown: %s", esp_err_to_name(err));
  }
}

/* ============================================================================
 *  Aplicar modo de energía
 * ============================================================================
 */
static void apply_power_mode(power_mode_t mode) {
  static power_mode_t last_mode = POWER_MODE_ACTIVE;
  if (mode == last_mode)
    return;

  const char *mode_names[] = {"ACTIVO", "MODEM-SLEEP", "TWT"};
  ESP_LOGI(TAG_MODE, "━━━ Cambio de modo: %s → %s ━━━", mode_names[last_mode],
           mode_names[mode]);

  /* Limpiar modo anterior */
  if (last_mode == POWER_MODE_TWT) {
    twt_teardown();
  }

  switch (mode) {
  case POWER_MODE_ACTIVE:
    /* Sin power management — máxima potencia */
    esp_wifi_set_ps(WIFI_PS_NONE);
    ESP_LOGI(TAG_MODE, "Modo ACTIVO: Wi-Fi siempre encendido");
    break;

  case POWER_MODE_MODEM_SLEEP:
    /* Modem-sleep clásico (escucha cada DTIM beacon) */
    esp_wifi_set_ps(WIFI_PS_MIN_MODEM);
    ESP_LOGI(TAG_MODE, "Modo MODEM-SLEEP: PS activado (DTIM)");
    break;

  case POWER_MODE_TWT: {
    /* Primero activar power save, luego negociar TWT */
    esp_wifi_set_ps(WIFI_PS_MIN_MODEM);

    /* Configurar Power Management para light-sleep automático */
    esp_pm_config_t pm_config = {
        .max_freq_mhz = 160,
        .min_freq_mhz = 10,
        .light_sleep_enable = true,
    };
    esp_err_t err = esp_pm_configure(&pm_config);
    if (err != ESP_OK) {
      ESP_LOGW(TAG_MODE, "PM configure error: %s (TWT funciona igual)",
               esp_err_to_name(err));
    }

    /* Negociar iTWT con el AP */
    twt_setup();
    ESP_LOGI(TAG_MODE, "Modo TWT: negociando con AP...");
    break;
  }
  }

  last_mode = mode;
  current_mode = mode;
}

/* ============================================================================
 *  Envío de telemetría UDP (JSON)
 * ============================================================================
 */
static void send_telemetry_udp(void) {
  if (!wifi_connected)
    return;

  int sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
  if (sock < 0) {
    ESP_LOGE(TAG_UDP, "Error creando socket: errno %d", errno);
    return;
  }

  struct sockaddr_in dest_addr = {
      .sin_family = AF_INET,
      .sin_port = htons(CONFIG_UDP_SERVER_PORT),
  };
  inet_pton(AF_INET, CONFIG_UDP_SERVER_IP, &dest_addr.sin_addr);

  /* Construir payload JSON */
  const char *mode_str[] = {"active", "modem_sleep", "twt"};
  int64_t uptime_ms = esp_timer_get_time() / 1000;

  char json_buf[256];
  int len = snprintf(json_buf, sizeof(json_buf),
                     "{"
                     "\"device\":\"ESP32-C6\","
                     "\"seq\":%lu,"
                     "\"mode\":\"%s\","
                     "\"twt_active\":%s,"
                     "\"uptime_ms\":%lld,"
                     "\"heap_free\":%lu,"
                     "\"rssi\":%d"
                     "}",
                     (unsigned long)telemetry_seq++, mode_str[current_mode],
                     twt_active ? "true" : "false", (long long)uptime_ms,
                     (unsigned long)esp_get_free_heap_size(),
                     0 /* Se actualiza abajo */
  );

  /* Obtener RSSI actual */
  wifi_ap_record_t ap_info;
  if (esp_wifi_sta_get_ap_info(&ap_info) == ESP_OK) {
    len = snprintf(json_buf, sizeof(json_buf),
                   "{"
                   "\"device\":\"ESP32-C6\","
                   "\"seq\":%lu,"
                   "\"mode\":\"%s\","
                   "\"twt_active\":%s,"
                   "\"uptime_ms\":%lld,"
                   "\"heap_free\":%lu,"
                   "\"rssi\":%d"
                   "}",
                   (unsigned long)(telemetry_seq - 1), mode_str[current_mode],
                   twt_active ? "true" : "false", (long long)uptime_ms,
                   (unsigned long)esp_get_free_heap_size(), ap_info.rssi);
  }

  int err = sendto(sock, json_buf, len, 0, (struct sockaddr *)&dest_addr,
                   sizeof(dest_addr));
  if (err < 0) {
    ESP_LOGE(TAG_UDP, "Error enviando UDP: errno %d", errno);
  } else {
    ESP_LOGI(TAG_UDP, "📡 Telemetría #%lu enviada (%d bytes): %s",
             (unsigned long)(telemetry_seq - 1), len, json_buf);
  }

  close(sock);
}

/* ============================================================================
 *  Tarea: Comprobación periódica de los GPIOs de modo
 * ============================================================================
 */
static void mode_check_task(void *pvParameters) {
  ESP_LOGI(TAG_MODE, "Tarea de selección de modo iniciada");

  while (1) {
    power_mode_t new_mode = gpio_read_mode();
    if (new_mode != current_mode) {
      apply_power_mode(new_mode);
    }
    vTaskDelay(pdMS_TO_TICKS(500)); /* Revisar cada 500 ms */
  }
}

/* ============================================================================
 *  Tarea: Envío periódico de telemetría
 * ============================================================================
 */
static void telemetry_task(void *pvParameters) {
  ESP_LOGI(TAG_UDP, "Tarea de telemetría iniciada (intervalo=%d ms)",
           CONFIG_TELEMETRY_INTERVAL_MS);

  /* Esperar a que Wi-Fi conecte */
  xEventGroupWaitBits(s_wifi_event_group, WIFI_CONNECTED_BIT, pdFALSE, pdFALSE,
                      portMAX_DELAY);

  while (1) {
    send_telemetry_udp();
    vTaskDelay(pdMS_TO_TICKS(CONFIG_TELEMETRY_INTERVAL_MS));
  }
}

/* ============================================================================
 *  MAIN — app_main()
 * ============================================================================
 */
void app_main(void) {
  ESP_LOGI(TAG, "╔══════════════════════════════════════════════════╗");
  ESP_LOGI(TAG, "║  Práctica 1: Optimización Energética Wi-Fi 6    ║");
  ESP_LOGI(TAG, "║  Target Wake Time (TWT) — ESP32-C6              ║");
  ESP_LOGI(TAG, "╚══════════════════════════════════════════════════╝");

  /* NVS — necesario para Wi-Fi */
  esp_err_t ret = nvs_flash_init();
  if (ret == ESP_ERR_NVS_NO_FREE_PAGES ||
      ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
    ESP_ERROR_CHECK(nvs_flash_erase());
    ret = nvs_flash_init();
  }
  ESP_ERROR_CHECK(ret);

  /* Inicializar GPIOs de selección de modo */
  gpio_mode_init();

  /* Inicializar Wi-Fi STA con 802.11ax */
  wifi_init_sta();

  /* Leer modo inicial */
  power_mode_t initial_mode = gpio_read_mode();
  ESP_LOGI(TAG, "Modo inicial: %d", initial_mode);
  apply_power_mode(initial_mode);

  /* Lanzar tareas */
  xTaskCreate(mode_check_task, "mode_check", 4096, NULL, 5, NULL);
  xTaskCreate(telemetry_task, "telemetry", 8192, NULL, 4, NULL);

  ESP_LOGI(TAG, "Sistema listo. Cambiar modo con GPIO%d y GPIO%d",
           CONFIG_GPIO_MODE_PIN_0, CONFIG_GPIO_MODE_PIN_1);
  ESP_LOGI(TAG, "  [0,0]=ACTIVO  [1,0]=MODEM-SLEEP  [0,1]=TWT");
}
