/**
 * ============================================================================
 *  Práctica 1 — Optimización Energética en Wi-Fi 6 mediante TWT
 * ============================================================================
 *
 *  Placa    : ESP32-C6-DevKitM-1
 *  Framework: ESP-IDF (via PlatformIO)
 *
 *  Funcionalidad:
 *    1. Comparativa de 5 modos (Wi-Fi 4 vs Wi-Fi 6 + TWT):
 *         0: WIFI4_ACTIVO      (802.11b/g/n, sin ahorro)
 *         1: WIFI4_MODEM_DTIM  (802.11b/g/n, Modem-sleep por DTIM + light-sleep)
 *         2: WIFI6_ACTIVO      (802.11ax,    sin ahorro)
 *         3: WIFI6_MODEM_DTIM  (802.11ax,    Modem-sleep por DTIM + light-sleep)
 *         4: WIFI6_ITWT        (802.11ax,    Individual TWT ~5 s / ~20 ms + light-sleep)
 *    2. Cambio de modo pulsando el botón BOOT (GPIO9):
 *         Guarda el siguiente modo en NVS y reinicia limpiamente.
 *         El botón funciona por interrupción (no despierta la CPU si no se pulsa).
 *    3. Envío periódico de telemetría JSON por UDP (incluye modo PHY negociado).
 *       En modo iTWT el envío se sincroniza con el despertar TWT.
 *    4. Respuesta a ICMP ping para medir RTT.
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
#include "esp_mac.h"
#include "esp_netif.h"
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
#include "driver/rmt_tx.h"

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
#ifndef CONFIG_UDP_SERVER_PORT
#define CONFIG_UDP_SERVER_PORT 5005
#endif
#ifndef CONFIG_TELEMETRY_INTERVAL_MS
#define CONFIG_TELEMETRY_INTERVAL_MS 5000
#endif
#ifndef CONFIG_CMD_PORT
#define CONFIG_CMD_PORT 5006
#endif
#ifndef CONFIG_TWT_WAKE_INTERVAL_SEC
#define CONFIG_TWT_WAKE_INTERVAL_SEC 5
#endif
#ifndef CONFIG_TWT_WAKE_DURATION_MS
#define CONFIG_TWT_WAKE_DURATION_MS 20
#endif

/* NVS: dónde se guarda el modo entre reinicios */
#define NVS_NAMESPACE "practica_twt"
#define NVS_KEY_MODE "mode"

#ifndef CONFIG_EST_AWAKE_MA
#define CONFIG_EST_AWAKE_MA 80
#endif
#ifndef CONFIG_EST_SLEEP_UA
#define CONFIG_EST_SLEEP_UA 180
#endif

/* Botón BOOT de la placa ESP32-C6-DevKitM-1 (activo a nivel bajo) */
#define BOOT_BUTTON_GPIO GPIO_NUM_9
/* LED RGB (WS2812) de la placa */
#define LED_GPIO GPIO_NUM_8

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

/* ---- Modos de operación (según Plan_Practica1_TWT.docx) ---- */
typedef enum {
  MODE_WIFI4_ACTIVO = 0,
  MODE_WIFI4_MODEM_DTIM,
  MODE_WIFI6_ACTIVO,
  MODE_WIFI6_MODEM_DTIM,
  MODE_WIFI6_ITWT,
  MODE_COUNT
} power_mode_t;

static const char *MODE_NAMES[MODE_COUNT] = {
    "WIFI4_ACTIVO",
    "WIFI4_MODEM_DTIM",
    "WIFI6_ACTIVO",
    "WIFI6_MODEM_DTIM",
    "WIFI6_ITWT",
};

/* Modo actual. Se carga de NVS en app_main().
 * (Antes era RTC_DATA_ATTR, pero el bootloader reinicializa esas variables
 *  tras esp_restart(), así que el modo volvía siempre a 0.) */
static power_mode_t current_mode = MODE_WIFI4_ACTIVO;

static TaskHandle_t s_mode_task = NULL;
static TaskHandle_t s_telemetry_task = NULL;

static volatile bool twt_active = false;
static volatile bool wifi_connected = false;
static int s_retry_num = 0;
#define MAX_RETRY 10
static esp_timer_handle_t s_retry_timer = NULL;   /* reintento lento de conexión */

static void retry_connect_cb(void *arg) {
  ESP_LOGW("WIFI", "Reintentando conectar al AP...");
  esp_wifi_connect();
}

static uint32_t telemetry_seq = 0;

/* IP del PC que recibe la telemetría (orden de red). 0 = aún desconocida:
 * mientras tanto se envía por broadcast a toda la subred. El panel responde
 * con "HELLO" al puerto de órdenes y a partir de ahí se envía solo a él.
 * Así funciona en cualquier red sin configurar la IP del PC. */
static volatile uint32_t s_server_ip = 0;

/* ============================================================================
 *  Helpers de modo
 * ============================================================================
 */
static bool mode_uses_wifi6(power_mode_t mode) {
  return mode >= MODE_WIFI6_ACTIVO;
}

static bool mode_uses_power_save(power_mode_t mode) {
  return mode == MODE_WIFI4_MODEM_DTIM ||
         mode == MODE_WIFI6_MODEM_DTIM ||
         mode == MODE_WIFI6_ITWT;
}

/* ============================================================================
 *  LED RGB: color del modo mientras arranca/conecta, apagado después
 * ============================================================================
 *  El LED solo se usa como indicador al arrancar. Se apaga y se libera su
 *  periférico (RMT) en cuanto hay conexión, porque mientras está activo
 *  impide el light-sleep y además consume: falsearía las medidas.
 *    rojo=0 · naranja=1 · morado=2 · azul=3 · verde=4 · blanco=BOOT pulsado
 */
static const uint8_t MODE_LED_RGB[MODE_COUNT][3] = {
    {40, 0, 0}, {40, 15, 0}, {25, 0, 40}, {0, 10, 40}, {0, 40, 0}};
/* Control directo del WS2812 con el periférico RMT (sin librerías externas).
 * Cada bit es un pulso: "0" = 0,3 µs alto + 0,9 µs bajo; "1" = 0,9 + 0,3 µs.
 * El LED recibe 3 bytes en orden verde-rojo-azul. */
static rmt_channel_handle_t s_led_chan = NULL;
static rmt_encoder_handle_t s_led_enc = NULL;

static void led_show(uint8_t r, uint8_t g, uint8_t b) {
  if (s_led_chan == NULL) {
    rmt_tx_channel_config_t chan_cfg = {
        .gpio_num = LED_GPIO,
        .clk_src = RMT_CLK_SRC_DEFAULT,
        .resolution_hz = 10 * 1000 * 1000, /* 1 tick = 0,1 µs */
        .mem_block_symbols = 48,
        .trans_queue_depth = 2,
    };
    rmt_bytes_encoder_config_t enc_cfg = {
        .bit0 = {.level0 = 1, .duration0 = 3, .level1 = 0, .duration1 = 9},
        .bit1 = {.level0 = 1, .duration0 = 9, .level1 = 0, .duration1 = 3},
        .flags.msb_first = 1,
    };
    if (rmt_new_tx_channel(&chan_cfg, &s_led_chan) != ESP_OK) {
      s_led_chan = NULL;
      return;
    }
    if (rmt_new_bytes_encoder(&enc_cfg, &s_led_enc) != ESP_OK ||
        rmt_enable(s_led_chan) != ESP_OK) {
      if (s_led_enc) {
        rmt_del_encoder(s_led_enc);
        s_led_enc = NULL;
      }
      rmt_del_channel(s_led_chan);
      s_led_chan = NULL;
      return;
    }
  }
  const uint8_t grb[3] = {g, r, b};
  rmt_transmit_config_t tx_cfg = {.loop_count = 0};
  if (rmt_transmit(s_led_chan, s_led_enc, grb, sizeof(grb), &tx_cfg) == ESP_OK) {
    rmt_tx_wait_all_done(s_led_chan, 100);
  }
}

static void led_off(void) {
  if (s_led_chan != NULL) {
    led_show(0, 0, 0);
    vTaskDelay(pdMS_TO_TICKS(1)); /* >50 µs en bajo para "fijar" el color */
    /* Liberar el RMT: mientras está activo bloquea el light-sleep */
    rmt_disable(s_led_chan);
    rmt_del_channel(s_led_chan);
    rmt_del_encoder(s_led_enc);
    s_led_chan = NULL;
    s_led_enc = NULL;
  }
}

/* ============================================================================
 *  Estimación de corriente por software
 * ============================================================================
 *  La placa no tiene sensor de corriente, pero sí sabe cuánto tiempo pasa
 *  dormida (light-sleep): ESP-IDF llama a on_light_sleep_exit() cada vez que
 *  se despierta, con el tiempo que ha dormido. Con eso:
 *
 *    I_estimada = %dormida × I_sueño + %despierta × I_despierta
 *
 *  I_sueño (~0,18 mA) e I_despierta (~80 mA, radio escuchando) son valores
 *  aproximados de la hoja de datos del ESP32-C6 (configurables en menuconfig).
 *  Estima solo el chip (3,3 V); un medidor USB mide la placa entera a 5 V,
 *  así que marcará algo más, pero las diferencias entre modos deben coincidir.
 */
static volatile int64_t s_slept_us_total = 0;
static volatile uint32_t s_sleep_count = 0;

#if CONFIG_PM_LIGHT_SLEEP_CALLBACKS
static esp_err_t IRAM_ATTR on_light_sleep_exit(int64_t slept_us, void *arg) {
  if (slept_us > 0) {
    s_slept_us_total += slept_us;
    s_sleep_count++;
  }
  return ESP_OK;
}
#endif

static void sleep_stats_init(void) {
#if CONFIG_PM_LIGHT_SLEEP_CALLBACKS
  esp_pm_sleep_cbs_register_config_t cbs = {.exit_cb = on_light_sleep_exit};
  esp_err_t err = esp_pm_light_sleep_register_cbs(&cbs);
  if (err != ESP_OK) {
    ESP_LOGW(TAG, "No se pudo registrar el contador de sueño: %s",
             esp_err_to_name(err));
  }
#else
  ESP_LOGW(TAG, "CONFIG_PM_LIGHT_SLEEP_CALLBACKS desactivado: la corriente "
                "estimada asumirá que la placa nunca duerme");
#endif
}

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
      xEventGroupClearBits(s_wifi_event_group, WIFI_CONNECTED_BIT);
      if (s_retry_num < MAX_RETRY) {
        esp_wifi_connect();
        s_retry_num++;
        ESP_LOGW(TAG_WIFI, "Reintento %d/%d", s_retry_num, MAX_RETRY);
      } else {
        /* No rendirse: el router puede arrancar más tarde (p. ej. la placa
         * router). Se sigue intentando cada 5 s con un temporizador. */
        if (!(xEventGroupGetBits(s_wifi_event_group) & WIFI_FAIL_BIT)) {
          xEventGroupSetBits(s_wifi_event_group, WIFI_FAIL_BIT);
          ESP_LOGE(TAG_WIFI, "Conexión fallida tras %d intentos; reintento cada 5 s",
                   MAX_RETRY);
        }
        if (s_retry_timer) {
          esp_timer_stop(s_retry_timer);
          esp_timer_start_once(s_retry_timer, 5 * 1000 * 1000);
        }
      }
      break;

    /* ---- Eventos iTWT ---- */
    case WIFI_EVENT_ITWT_SETUP: {
      wifi_event_sta_itwt_setup_t *setup =
          (wifi_event_sta_itwt_setup_t *)event_data;
      /* En ESP-IDF el éxito se indica con status == 1 (ITWT_SETUP_SUCCESS en el
       * ejemplo oficial examples/wifi/itwt), NO con 0. Los fallos usan los
       * códigos ESP_ERR_WIFI_TWT_SETUP_*. */
      if (setup->status == 1) {
        double wake_invl_s =
            (setup->config.wake_invl_mant *
             (double)(1ULL << setup->config.wake_invl_expn)) /
            1e6;
        double wake_dura_ms =
            (setup->config.min_wake_dura *
             (setup->config.wake_duration_unit == 1 ? 1024.0 : 256.0)) / 1000.0;
        ESP_LOGI(TAG_TWT,
                 "✅ iTWT SETUP aceptado — flow_id=%d, intervalo=%.3f s, "
                 "ventana=%.2f ms",
                 setup->config.flow_id, wake_invl_s, wake_dura_ms);
        twt_active = true;
      } else {
        const char *why =
            setup->status == ESP_ERR_WIFI_TWT_SETUP_REJECT
                ? "el router lo RECHAZA (no admite TWT o lo tiene desactivado)"
            : setup->status == ESP_ERR_WIFI_TWT_SETUP_TIMEOUT
                ? "el router NO RESPONDE a la petición (no admite TWT)"
            : setup->status == ESP_ERR_WIFI_TWT_SETUP_TXFAIL
                ? "no se pudo enviar la petición"
                : "error desconocido";
        ESP_LOGW(TAG_TWT, "❌ iTWT SETUP rechazado — %s (status=%d, reason=%d)",
                 why, (int)setup->status, setup->reason);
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

    case WIFI_EVENT_ITWT_SUSPEND:
      ESP_LOGI(TAG_TWT, "iTWT SUSPEND");
      break;

    /* Inicio de una ventana TWT (service period): avisar a la tarea de
     * telemetría para que transmita dentro de la ventana negociada. */
    case WIFI_EVENT_TWT_WAKEUP:
      if (s_telemetry_task != NULL) {
        xTaskNotifyGive(s_telemetry_task);
      }
      break;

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
 *  Inicialización Wi-Fi STA según el modo activo
 * ============================================================================
 */
static void wifi_init_sta(power_mode_t mode) {
  s_wifi_event_group = xEventGroupCreate();
  const esp_timer_create_args_t targs = {.callback = retry_connect_cb,
                                         .name = "wifi_retry"};
  esp_timer_create(&targs, &s_retry_timer);

  ESP_ERROR_CHECK(esp_netif_init());
  ESP_ERROR_CHECK(esp_event_loop_create_default());
  esp_netif_create_default_wifi_sta();

  wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
  ESP_ERROR_CHECK(esp_wifi_init(&cfg));

  uint8_t mac[6];
  if (esp_wifi_get_mac(WIFI_IF_STA, mac) == ESP_OK) {
    ESP_LOGI(TAG_WIFI, "MAC STA: %02X:%02X:%02X:%02X:%02X:%02X",
             mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
  }

  ESP_ERROR_CHECK(esp_event_handler_instance_register(
      WIFI_EVENT, ESP_EVENT_ANY_ID, &wifi_event_handler, NULL, NULL));
  ESP_ERROR_CHECK(esp_event_handler_instance_register(
      IP_EVENT, IP_EVENT_STA_GOT_IP, &wifi_event_handler, NULL, NULL));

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

  /* Protocolo: Wi-Fi 4 (11b/g/n) o Wi-Fi 6 (11b/g/n/ax) */
  uint8_t proto = WIFI_PROTOCOL_11B | WIFI_PROTOCOL_11G | WIFI_PROTOCOL_11N;
  if (mode_uses_wifi6(mode)) {
    proto |= WIFI_PROTOCOL_11AX;
  }
  ESP_ERROR_CHECK(esp_wifi_set_protocol(WIFI_IF_STA, proto));

  ESP_ERROR_CHECK(esp_wifi_start());
  ESP_LOGI(TAG_WIFI, "Wi-Fi STA inicializada (%s)",
           mode_uses_wifi6(mode) ? "802.11ax / Wi-Fi 6" : "802.11b/g/n / Wi-Fi 4");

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
 *  Persistencia del modo en NVS
 * ============================================================================
 */
static power_mode_t mode_load(void) {
  nvs_handle_t h;
  uint8_t value = MODE_WIFI4_ACTIVO;
  if (nvs_open(NVS_NAMESPACE, NVS_READONLY, &h) == ESP_OK) {
    nvs_get_u8(h, NVS_KEY_MODE, &value); /* si no existe, se queda en 0 */
    nvs_close(h);
  }
  return (value < MODE_COUNT) ? (power_mode_t)value : MODE_WIFI4_ACTIVO;
}

static void mode_save(power_mode_t mode) {
  nvs_handle_t h;
  esp_err_t err = nvs_open(NVS_NAMESPACE, NVS_READWRITE, &h);
  if (err == ESP_OK) {
    err = nvs_set_u8(h, NVS_KEY_MODE, (uint8_t)mode);
    if (err == ESP_OK) {
      err = nvs_commit(h);
    }
    nvs_close(h);
  }
  if (err != ESP_OK) {
    ESP_LOGE(TAG_MODE, "No se pudo guardar el modo en NVS: %s",
             esp_err_to_name(err));
  }
}

/* ============================================================================
 *  Botón BOOT (GPIO9) — Cambio de modo y despertar desde light-sleep
 * ============================================================================
 *  Funciona por interrupción de nivel bajo: mientras no se pulse, la CPU no
 *  se despierta para mirarlo (antes se sondeaba cada 100 ms, lo que añadía
 *  10 despertares por segundo y falseaba el consumo de los modos de ahorro).
 */
static void IRAM_ATTR boot_button_isr(void *arg) {
  BaseType_t woken = pdFALSE;
  /* Desactivar hasta que la tarea procese la pulsación (si no, una
   * interrupción de nivel se repetiría continuamente mientras se pulsa). */
  gpio_intr_disable(BOOT_BUTTON_GPIO);
  if (s_mode_task != NULL) {
    vTaskNotifyGiveFromISR(s_mode_task, &woken);
  }
  portYIELD_FROM_ISR(woken);
}

static void boot_button_init(void) {
  gpio_config_t io_conf = {
      .pin_bit_mask = (1ULL << BOOT_BUTTON_GPIO),
      .mode = GPIO_MODE_INPUT,
      .pull_up_en = GPIO_PULLUP_ENABLE,
      .pull_down_en = GPIO_PULLDOWN_DISABLE,
      .intr_type = GPIO_INTR_LOW_LEVEL,
  };
  ESP_ERROR_CHECK(gpio_config(&io_conf));

  /* Permitir despertar desde light-sleep al pulsar BOOT (nivel bajo) */
  ESP_ERROR_CHECK(gpio_wakeup_enable(BOOT_BUTTON_GPIO, GPIO_INTR_LOW_LEVEL));
  ESP_ERROR_CHECK(esp_sleep_enable_gpio_wakeup());

  ESP_ERROR_CHECK(gpio_install_isr_service(0));
  ESP_ERROR_CHECK(gpio_isr_handler_add(BOOT_BUTTON_GPIO, boot_button_isr, NULL));

  ESP_LOGI(TAG_MODE, "Botón BOOT (GPIO%d) configurado para cambiar de modo",
           BOOT_BUTTON_GPIO);
}

/* ============================================================================
 *  iTWT — Setup (intervalo y ventana configurables en menuconfig)
 * ============================================================================
 *  Codificación del estándar:
 *    intervalo = mantisa × 2^exponente µs  (exponente fijo 10 → 1024 µs)
 *    ventana   = min_wake_dura × 256 µs
 *  Con los valores por defecto (5 s / 20 ms): mantisa 4883, min_wake_dura 78,
 *  igual que en el plan.
 */
#define TWT_WAKE_INVL_EXPN 10
#define TWT_WAKE_INVL_MANT                                                     \
  ((uint16_t)(((uint64_t)CONFIG_TWT_WAKE_INTERVAL_SEC * 1000000ULL +           \
               (1ULL << (TWT_WAKE_INVL_EXPN - 1))) >>                          \
              TWT_WAKE_INVL_EXPN))
#define TWT_MIN_WAKE_DURA                                                      \
  ((uint8_t)((CONFIG_TWT_WAKE_DURATION_MS * 1000 + 128) / 256))

static void twt_setup(void) {
  if (twt_active) {
    return;
  }

  wifi_twt_setup_config_t twt_cfg = {
      .setup_cmd = TWT_REQUEST,
      .flow_id = 0,
      .twt_id = 1,
      .flow_type = 0,                        /* 0 = Announced TWT */
      .trigger = 1,                          /* 1 = Trigger-enabled */
      .wake_invl_expn = TWT_WAKE_INVL_EXPN,
      .wake_invl_mant = TWT_WAKE_INVL_MANT,
      .wake_duration_unit = 0,               /* 0 = unidades de 256 µs */
      .min_wake_dura = TWT_MIN_WAKE_DURA,
      .timeout_time_ms = 5000,
  };

  ESP_LOGI(TAG_TWT,
           "Solicitando iTWT (%d s intervalo [mant=%u, exp=%u], %d ms ventana "
           "[%u × 256 µs])...",
           CONFIG_TWT_WAKE_INTERVAL_SEC, (unsigned)twt_cfg.wake_invl_mant,
           (unsigned)twt_cfg.wake_invl_expn, CONFIG_TWT_WAKE_DURATION_MS,
           (unsigned)twt_cfg.min_wake_dura);
  esp_err_t err = esp_wifi_sta_itwt_setup(&twt_cfg);
  if (err != ESP_OK) {
    ESP_LOGE(TAG_TWT, "Error enviando iTWT setup: %s", esp_err_to_name(err));
  }
}

/* ============================================================================
 *  Aplicar política de ahorro de energía del modo actual
 * ============================================================================
 */
static void apply_power_mode(power_mode_t mode) {
  ESP_LOGI(TAG_MODE, "━━━ Modo activo [%d/%d]: %s ━━━", mode, MODE_COUNT - 1,
           MODE_NAMES[mode]);

  if (!mode_uses_power_save(mode)) {
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));
    ESP_LOGI(TAG_MODE, "Power Save: OFF (radio siempre encendida)");
    return;
  }

  /* Modem-sleep + light-sleep automático para comparación justa (DTIM vs TWT) */
  ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_MIN_MODEM));

  esp_pm_config_t pm_config = {
      .max_freq_mhz = 160,
      .min_freq_mhz = 10,
      .light_sleep_enable = true,
  };
  esp_err_t err = esp_pm_configure(&pm_config);
  if (err != ESP_OK) {
    ESP_LOGW(TAG_MODE, "PM configure warning: %s", esp_err_to_name(err));
  } else {
    ESP_LOGI(TAG_MODE, "Power Save: MIN_MODEM + light-sleep habilitado");
  }

  if (mode == MODE_WIFI6_ITWT) {
    twt_setup();
  }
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
  bool unicast = (s_server_ip != 0);
  if (unicast) {
    dest_addr.sin_addr.s_addr = s_server_ip;
  } else {
    /* Broadcast dirigido a la subred: ip | ~máscara (p.ej. 192.168.4.255) */
    esp_netif_ip_info_t ipi;
    esp_netif_t *netif = esp_netif_get_handle_from_ifkey("WIFI_STA_DEF");
    if (netif && esp_netif_get_ip_info(netif, &ipi) == ESP_OK && ipi.ip.addr) {
      dest_addr.sin_addr.s_addr = ipi.ip.addr | ~ipi.netmask.addr;
    } else {
      dest_addr.sin_addr.s_addr = htonl(INADDR_BROADCAST);
    }
    int yes = 1;
    setsockopt(sock, SOL_SOCKET, SO_BROADCAST, &yes, sizeof(yes));
  }

  int rssi = 0;
  wifi_ap_record_t ap_info;
  if (esp_wifi_sta_get_ap_info(&ap_info) == ESP_OK) {
    rssi = ap_info.rssi;
  }

  /* Modo PHY realmente negociado con el AP (no lo que el AP anuncia:
   * ap_info.phy_11ax indica si el AP soporta 11ax, aunque nosotros
   * estemos conectados en Wi-Fi 4). */
  const char *phy = "?";
  wifi_phy_mode_t phymode;
  if (esp_wifi_sta_get_negotiated_phymode(&phymode) == ESP_OK) {
    switch (phymode) {
    case WIFI_PHY_MODE_HE20: phy = "HE20"; break;
    case WIFI_PHY_MODE_HT20: phy = "HT20"; break;
    case WIFI_PHY_MODE_HT40: phy = "HT40"; break;
    case WIFI_PHY_MODE_11G:  phy = "11g";  break;
    case WIFI_PHY_MODE_11B:  phy = "11b";  break;
    default:                 phy = "otro"; break;
    }
  }

  /* ---- Estimación de corriente desde el mensaje anterior ---- */
  static int64_t prev_t = 0, prev_slept = 0;
  static uint32_t prev_count = 0;
  int64_t now_us = esp_timer_get_time();
  int64_t slept = s_slept_us_total;
  uint32_t count = s_sleep_count;
  int64_t span = now_us - prev_t; /* primer mensaje: desde el arranque */
  double sleep_frac = span > 0 ? (double)(slept - prev_slept) / (double)span : 0;
  if (sleep_frac < 0) sleep_frac = 0;
  if (sleep_frac > 1) sleep_frac = 1;
  double wakes_per_s = span > 0 ? (count - prev_count) * 1e6 / (double)span : 0;
  double est_ma = sleep_frac * (CONFIG_EST_SLEEP_UA / 1000.0) +
                  (1.0 - sleep_frac) * CONFIG_EST_AWAKE_MA;
  prev_t = now_us;
  prev_slept = slept;
  prev_count = count;

  int64_t uptime_ms = now_us / 1000;
  char json_buf[384];
  int len = snprintf(
      json_buf, sizeof(json_buf),
      "{"
      "\"device\":\"ESP32-C6\","
      "\"seq\":%lu,"
      "\"mode\":\"%s\","
      "\"phy\":\"%s\","
      "\"twt_active\":%s,"
      "\"uptime_ms\":%lld,"
      "\"heap_free\":%lu,"
      "\"rssi\":%d,"
      "\"awake_pct\":%.2f,"
      "\"wakeups_s\":%.2f,"
      "\"est_ma\":%.2f,"
      "\"dst\":\"%s\""
      "}",
      (unsigned long)telemetry_seq++, MODE_NAMES[current_mode], phy,
      twt_active ? "true" : "false", (long long)uptime_ms,
      (unsigned long)esp_get_free_heap_size(), rssi,
      (1.0 - sleep_frac) * 100.0, wakes_per_s, est_ma, unicast ? "u" : "b");

  int err = sendto(sock, json_buf, len, 0, (struct sockaddr *)&dest_addr,
                   sizeof(dest_addr));
  if (err < 0) {
    ESP_LOGE(TAG_UDP, "Error enviando UDP: errno %d", errno);
  } else {
    ESP_LOGI(TAG_UDP, "📡 Telemetría #%lu (%d B): %s",
             (unsigned long)(telemetry_seq - 1), len, json_buf);
  }

  close(sock);
}

/* ============================================================================
 *  Tarea: Lectura del botón BOOT para cambiar de modo (reinicio limpio)
 * ============================================================================
 */
static void mode_check_task(void *pvParameters) {
  while (1) {
    /* Bloqueada (sin consumir CPU) hasta que la ISR del botón avise */
    ulTaskNotifyTake(pdTRUE, portMAX_DELAY);

    vTaskDelay(pdMS_TO_TICKS(50)); /* Antirrebote */
    if (gpio_get_level(BOOT_BUTTON_GPIO) == 0) {
      power_mode_t next_mode = (power_mode_t)((current_mode + 1) % MODE_COUNT);
      ESP_LOGI(TAG_MODE, "Botón BOOT pulsado → cambiando a %s y reiniciando...",
               MODE_NAMES[next_mode]);
      mode_save(next_mode);
      led_show(40, 40, 40); /* destello blanco: pulsación recibida */

      /* Esperar a que suelte el botón para no entrar en bootloader */
      while (gpio_get_level(BOOT_BUTTON_GPIO) == 0) {
        vTaskDelay(pdMS_TO_TICKS(50));
      }
      vTaskDelay(pdMS_TO_TICKS(100));
      esp_restart();
    }

    /* Rebote o falsa alarma: volver a armar la interrupción */
    gpio_intr_enable(BOOT_BUTTON_GPIO);
  }
}

/* ============================================================================
 *  Tarea: órdenes por UDP desde el PC (puerto CONFIG_CMD_PORT)
 * ============================================================================
 *  Permite cambiar de modo sin pulsar BOOT (lo usa tools/panel.py):
 *    "MODE <n>"  → pasa al modo n (0..4) y reinicia
 *    "NEXT"      → pasa al siguiente modo y reinicia
 *    "HELLO"     → el panel se presenta; la telemetría pasa a ir solo a él
 *  El socket queda bloqueado en recvfrom(): no añade despertares, así que no
 *  altera el consumo. En modo TWT la orden llega en la siguiente ventana.
 */
static void command_task(void *pvParameters) {
  xEventGroupWaitBits(s_wifi_event_group, WIFI_CONNECTED_BIT, pdFALSE, pdFALSE,
                      portMAX_DELAY);

  int sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
  if (sock < 0) {
    ESP_LOGE(TAG_MODE, "Error creando socket de órdenes: errno %d", errno);
    vTaskDelete(NULL);
    return;
  }
  struct sockaddr_in addr = {
      .sin_family = AF_INET,
      .sin_port = htons(CONFIG_CMD_PORT),
      .sin_addr.s_addr = htonl(INADDR_ANY),
  };
  if (bind(sock, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
    ESP_LOGE(TAG_MODE, "Error en bind del puerto de órdenes: errno %d", errno);
    close(sock);
    vTaskDelete(NULL);
    return;
  }
  ESP_LOGI(TAG_MODE, "Escuchando órdenes UDP en el puerto %d", CONFIG_CMD_PORT);

  char buf[32];
  while (1) {
    struct sockaddr_in src;
    socklen_t slen = sizeof(src);
    int len = recvfrom(sock, buf, sizeof(buf) - 1, 0, (struct sockaddr *)&src,
                       &slen);
    if (len <= 0) {
      continue;
    }
    buf[len] = '\0';

    if (strncmp(buf, "HELLO", 5) == 0) {
      /* El panel se presenta: enviarle la telemetría solo a él */
      if (s_server_ip != src.sin_addr.s_addr) {
        s_server_ip = src.sin_addr.s_addr;
        char ipstr[16];
        inet_ntop(AF_INET, &src.sin_addr, ipstr, sizeof(ipstr));
        ESP_LOGI(TAG_UDP, "Panel encontrado en %s: telemetría directa", ipstr);
      }
      const char *ok = "OK HELLO";
      sendto(sock, ok, strlen(ok), 0, (struct sockaddr *)&src, slen);
      continue;
    }

    int target = -1;
    if (strncmp(buf, "NEXT", 4) == 0) {
      target = (current_mode + 1) % MODE_COUNT;
    } else if (strncmp(buf, "MODE ", 5) == 0) {
      target = atoi(buf + 5);
    }

    if (target < 0 || target >= MODE_COUNT) {
      const char *err = "ERR";
      sendto(sock, err, strlen(err), 0, (struct sockaddr *)&src, slen);
      continue;
    }

    char reply[48];
    int rlen = snprintf(reply, sizeof(reply), "OK %s", MODE_NAMES[target]);
    sendto(sock, reply, rlen, 0, (struct sockaddr *)&src, slen);

    if (target == current_mode) {
      continue; /* ya estamos en ese modo */
    }
    ESP_LOGI(TAG_MODE, "Orden UDP → cambiando a %s y reiniciando...",
             MODE_NAMES[target]);
    mode_save((power_mode_t)target);
    vTaskDelay(pdMS_TO_TICKS(200)); /* dar tiempo a que salga la respuesta */
    esp_restart();
  }
}

/* ============================================================================
 *  Tarea: Envío periódico de telemetría
 * ============================================================================
 *  - Modos sin TWT: un envío cada CONFIG_TELEMETRY_INTERVAL_MS.
 *  - Modo iTWT con acuerdo activo: se espera al evento de despertar TWT y se
 *    transmite dentro de la ventana, para no provocar despertares extra.
 *    Si no llegan eventos (p.ej. el AP rechazó el TWT), se envía igualmente
 *    al cumplirse el doble del intervalo.
 */
static void telemetry_task(void *pvParameters) {
  xEventGroupWaitBits(s_wifi_event_group, WIFI_CONNECTED_BIT, pdFALSE, pdFALSE,
                      portMAX_DELAY);

  /* Si la conexión llegó tarde (router arrancado después), apagar aquí el
   * LED rojo y pedir el TWT, que en el arranque no se pudo negociar. */
  led_off();
  if (current_mode == MODE_WIFI6_ITWT && !twt_active) {
    vTaskDelay(pdMS_TO_TICKS(1000));
    twt_setup();
  }

  const int64_t interval_us = (int64_t)CONFIG_TELEMETRY_INTERVAL_MS * 1000;
  int64_t last_send_us = 0;

  while (1) {
    if (current_mode == MODE_WIFI6_ITWT && twt_active) {
      uint32_t woke = ulTaskNotifyTake(
          pdTRUE, pdMS_TO_TICKS(2 * CONFIG_TELEMETRY_INTERVAL_MS));
      int64_t now = esp_timer_get_time();
      /* Margen del 10 % por si la ventana llega un poco antes de tiempo */
      if (woke == 0 || now - last_send_us >= interval_us * 9 / 10) {
        send_telemetry_udp();
        last_send_us = now;
      }
      continue;
    }

    send_telemetry_udp();
    last_send_us = esp_timer_get_time();

    if (current_mode != MODE_WIFI6_ITWT) {
      vTaskDelay(pdMS_TO_TICKS(CONFIG_TELEMETRY_INTERVAL_MS));
    } else {
      /* iTWT aún no aceptado: esperar el intervalo, pero salir en cuanto el
       * AP acepte el acuerdo para pasar a enviar sincronizado. */
      for (int waited = 0; waited < CONFIG_TELEMETRY_INTERVAL_MS && !twt_active;
           waited += 500) {
        vTaskDelay(pdMS_TO_TICKS(500));
      }
    }
  }
}

/* ============================================================================
 *  MAIN — app_main()
 * ============================================================================
 */
void app_main(void) {
  esp_err_t ret = nvs_flash_init();
  if (ret == ESP_ERR_NVS_NO_FREE_PAGES ||
      ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
    ESP_ERROR_CHECK(nvs_flash_erase());
    ret = nvs_flash_init();
  }
  ESP_ERROR_CHECK(ret);

  /* El modo se conserva en NVS: sobrevive a esp_restart(), a un brown-out y
   * a desconectar la placa. Solo cambia al pulsar BOOT. */
  current_mode = mode_load();

  ESP_LOGI(TAG, "╔══════════════════════════════════════════════════╗");
  ESP_LOGI(TAG, "║  Práctica 1: Wi-Fi 4 vs Wi-Fi 6 (TWT) — ESP32-C6 ║");
  ESP_LOGI(TAG, "║  Modo actual: %-34s ║", MODE_NAMES[current_mode]);
  ESP_LOGI(TAG, "╚══════════════════════════════════════════════════╝");
  ESP_LOGI(TAG, "Motivo del último reinicio: %d", (int)esp_reset_reason());

  /* Crear las tareas antes de conectar para que existan sus handles
   * cuando lleguen los eventos (botón, despertar TWT). */
  /* LED con el color del modo mientras arranca y conecta */
  led_show(MODE_LED_RGB[current_mode][0], MODE_LED_RGB[current_mode][1],
           MODE_LED_RGB[current_mode][2]);
  sleep_stats_init();

  xTaskCreate(mode_check_task, "mode_check", 4096, NULL, 5, &s_mode_task);
  boot_button_init();

  wifi_init_sta(current_mode);
  if (wifi_connected) {
    vTaskDelay(pdMS_TO_TICKS(1500));
    led_off(); /* conectado: apagar para no falsear el consumo */
  } else {
    led_show(60, 0, 0); /* rojo fijo: no conecta (revisa nombre/contraseña) */
  }
  apply_power_mode(current_mode);

  xTaskCreate(telemetry_task, "telemetry", 8192, NULL, 4, &s_telemetry_task);
  xTaskCreate(command_task, "command", 4096, NULL, 4, NULL);

  ESP_LOGI(TAG, "Sistema listo. Pulsa el botón BOOT (GPIO%d) para pasar al siguiente modo.",
           BOOT_BUTTON_GPIO);
}
