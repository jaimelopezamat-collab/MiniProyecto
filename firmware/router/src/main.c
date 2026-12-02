/**
 * ============================================================================
 *  Práctica 1 — Placa ROUTER (punto de acceso Wi-Fi)
 * ============================================================================
 *
 *  Placa    : ESP32-C6-DevKitM-1
 *  Framework: ESP-IDF (via PlatformIO)
 *
 *  Convierte la placa en un punto de acceso (SoftAP) al que se conectan la
 *  placa medida (firmware/estacion) y el PC con el panel. Así se puede hacer
 *  la práctica sin depender del router del laboratorio.
 *
 *  - Crea la red CONFIG_WIFI_SSID / CONFIG_WIFI_PASSWORD (WPA2) en 2,4 GHz,
 *    con el canal, el periodo de beacon y el periodo DTIM de menuconfig.
 *  - Reparte IP por DHCP (red 192.168.4.0/24; el router es 192.168.4.1).
 *  - Intenta anunciar 802.11ax (Wi-Fi 6). Si el driver no lo admite en modo
 *    AP, se queda en 802.11b/g/n y lo indica.
 *  - Cada 5 s envía por broadcast al puerto 5005 un JSON de estado con los
 *    clientes conectados (MAC, IP, RSSI, Wi-Fi 4/6), que muestra el panel.
 *  - LED: blanco al arrancar · cian sin clientes · verde con clientes.
 *
 *  LIMITACIÓN IMPORTANTE: en ESP-IDF todas las funciones TWT son de estación
 *  (esp_wifi_sta_itwt_*). Un ESP32-C6 en modo router no acepta acuerdos TWT,
 *  así que con este router el modo WIFI6_ITWT de la estación será rechazado.
 *  Para medir TWT hace falta un router Wi-Fi 6 comercial con TWT activado.
 * ============================================================================
 */

#include <stdio.h>
#include <string.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#include "esp_event.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "esp_wifi_ap_get_sta_list.h"
#include "nvs_flash.h"

#include "lwip/sockets.h"

#include "driver/rmt_tx.h"

#ifndef CONFIG_WIFI_SSID
#define CONFIG_WIFI_SSID "TWT_Lab_C6"
#endif
#ifndef CONFIG_WIFI_PASSWORD
#define CONFIG_WIFI_PASSWORD "practica1234"
#endif
#ifndef CONFIG_ROUTER_CHANNEL
#define CONFIG_ROUTER_CHANNEL 6
#endif
#ifndef CONFIG_ROUTER_DTIM
#define CONFIG_ROUTER_DTIM 3
#endif
#ifndef CONFIG_ROUTER_BEACON_TU
#define CONFIG_ROUTER_BEACON_TU 100
#endif
#ifndef CONFIG_ROUTER_MAX_CLIENTS
#define CONFIG_ROUTER_MAX_CLIENTS 4
#endif
#ifndef CONFIG_STATUS_PORT
#define CONFIG_STATUS_PORT 5005
#endif

#define LED_GPIO GPIO_NUM_8

static const char *TAG = "ROUTER";
static bool s_ax = false;      /* ¿se aceptó 802.11ax en modo AP? */
static int s_clients = 0;

/* ============================================================================
 *  LED RGB (WS2812) por RMT — mismo método que la estación
 * ============================================================================
 */
static rmt_channel_handle_t s_led_chan = NULL;
static rmt_encoder_handle_t s_led_enc = NULL;

static void led_show(uint8_t r, uint8_t g, uint8_t b) {
  if (s_led_chan == NULL) {
    rmt_tx_channel_config_t chan_cfg = {
        .gpio_num = LED_GPIO,
        .clk_src = RMT_CLK_SRC_DEFAULT,
        .resolution_hz = 10 * 1000 * 1000,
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
      ESP_LOGW(TAG, "No se pudo iniciar el LED");
      return;
    }
  }
  const uint8_t grb[3] = {g, r, b};
  rmt_transmit_config_t tx_cfg = {.loop_count = 0};
  if (rmt_transmit(s_led_chan, s_led_enc, grb, sizeof(grb), &tx_cfg) == ESP_OK) {
    rmt_tx_wait_all_done(s_led_chan, 100);
  }
}

static void led_update(void) {
  if (s_clients > 0) {
    led_show(0, 30, 0);   /* verde: hay clientes */
  } else {
    led_show(0, 20, 20);  /* cian: router activo, sin clientes */
  }
}

/* ============================================================================
 *  Eventos
 * ============================================================================
 */
static void event_handler(void *arg, esp_event_base_t base, int32_t id,
                          void *data) {
  if (base == WIFI_EVENT && id == WIFI_EVENT_AP_STACONNECTED) {
    wifi_event_ap_staconnected_t *e = (wifi_event_ap_staconnected_t *)data;
    s_clients++;
    ESP_LOGI(TAG, "➕ Cliente conectado " MACSTR " (aid=%d) — %d cliente(s)",
             MAC2STR(e->mac), e->aid, s_clients);
    /* El LED NO se toca aquí: esta función corre en la tarea de eventos del
     * sistema, con poca pila; status_task lo actualiza en ≤ 0,5 s. */
  } else if (base == WIFI_EVENT && id == WIFI_EVENT_AP_STADISCONNECTED) {
    wifi_event_ap_stadisconnected_t *e = (wifi_event_ap_stadisconnected_t *)data;
    if (s_clients > 0) s_clients--;
    ESP_LOGI(TAG, "➖ Cliente desconectado " MACSTR " (motivo %d) — %d cliente(s)",
             MAC2STR(e->mac), e->reason, s_clients);
  } else if (base == IP_EVENT && id == IP_EVENT_ASSIGNED_IP_TO_CLIENT) {
    ip_event_assigned_ip_to_client_t *e = (ip_event_assigned_ip_to_client_t *)data;
    ESP_LOGI(TAG, "🌐 IP " IPSTR " asignada a " MACSTR, IP2STR(&e->ip),
             MAC2STR(e->mac));
  }
}

/* ============================================================================
 *  Punto de acceso
 * ============================================================================
 */
static void softap_start(void) {
  ESP_ERROR_CHECK(esp_netif_init());
  ESP_ERROR_CHECK(esp_event_loop_create_default());
  esp_netif_create_default_wifi_ap();

  wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
  ESP_ERROR_CHECK(esp_wifi_init(&cfg));
  ESP_ERROR_CHECK(esp_event_handler_instance_register(
      WIFI_EVENT, ESP_EVENT_ANY_ID, &event_handler, NULL, NULL));
  ESP_ERROR_CHECK(esp_event_handler_instance_register(
      IP_EVENT, IP_EVENT_ASSIGNED_IP_TO_CLIENT, &event_handler, NULL, NULL));

  wifi_config_t ap = {
      .ap = {
          .ssid = CONFIG_WIFI_SSID,
          .ssid_len = strlen(CONFIG_WIFI_SSID),
          .password = CONFIG_WIFI_PASSWORD,
          .channel = CONFIG_ROUTER_CHANNEL,
          .max_connection = CONFIG_ROUTER_MAX_CLIENTS,
          .authmode = WIFI_AUTH_WPA2_PSK,
          .beacon_interval = CONFIG_ROUTER_BEACON_TU,
          .dtim_period = CONFIG_ROUTER_DTIM,
          .pmf_cfg = {.required = false},
      },
  };
  if (strlen(CONFIG_WIFI_PASSWORD) == 0) {
    ap.ap.authmode = WIFI_AUTH_OPEN;
  }

  ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_AP));
  ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_AP, &ap));

  /* Intentar Wi-Fi 6; si el modo AP no lo admite, quedarse en b/g/n */
  uint8_t proto_ax = WIFI_PROTOCOL_11B | WIFI_PROTOCOL_11G |
                     WIFI_PROTOCOL_11N | WIFI_PROTOCOL_11AX;
  esp_err_t err = esp_wifi_set_protocol(WIFI_IF_AP, proto_ax);
  if (err != ESP_OK) {
    ESP_LOGW(TAG, "802.11ax no admitido en modo router (%s): se usa b/g/n",
             esp_err_to_name(err));
    esp_wifi_set_protocol(WIFI_IF_AP, WIFI_PROTOCOL_11B | WIFI_PROTOCOL_11G |
                                          WIFI_PROTOCOL_11N);
  }
  esp_wifi_set_bandwidth(WIFI_IF_AP, WIFI_BW20);

  ESP_ERROR_CHECK(esp_wifi_start());

  uint8_t proto = 0;
  esp_wifi_get_protocol(WIFI_IF_AP, &proto);
  s_ax = (proto & WIFI_PROTOCOL_11AX) != 0;

  uint8_t mac[6];
  esp_wifi_get_mac(WIFI_IF_AP, mac);
  ESP_LOGI(TAG, "╔══════════════════════════════════════════════════╗");
  ESP_LOGI(TAG, "║  Router de la práctica activo                    ║");
  ESP_LOGI(TAG, "╚══════════════════════════════════════════════════╝");
  ESP_LOGI(TAG, "Red: «%s»  canal %d  beacon %d TU  DTIM %d",
           CONFIG_WIFI_SSID, CONFIG_ROUTER_CHANNEL, CONFIG_ROUTER_BEACON_TU,
           CONFIG_ROUTER_DTIM);
  ESP_LOGI(TAG, "MAC " MACSTR " · IP 192.168.4.1 · %s", MAC2STR(mac),
           s_ax ? "Wi-Fi 6 (11ax) anunciado" : "Wi-Fi 4 (11b/g/n)");
  ESP_LOGW(TAG, "Este router NO acepta TWT: el modo WIFI6_ITWT será rechazado.");
}

/* ============================================================================
 *  Estado por broadcast (lo muestra el panel)
 * ============================================================================
 */
static void status_task(void *arg) {
  int sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
  int yes = 1;
  setsockopt(sock, SOL_SOCKET, SO_BROADCAST, &yes, sizeof(yes));
  struct sockaddr_in dst = {
      .sin_family = AF_INET,
      .sin_port = htons(CONFIG_STATUS_PORT),
      .sin_addr.s_addr = inet_addr("192.168.4.255"),
  };

  static char buf[1024];
  static wifi_sta_list_t list;
  static wifi_sta_mac_ip_list_t ips;
  int shown_clients = -1;   /* nº de clientes que muestra el LED */
  int tick = 0;
  while (1) {
    vTaskDelay(pdMS_TO_TICKS(500));

    /* LED: cian sin clientes, verde con clientes (se actualiza desde aquí,
     * nunca desde el manejador de eventos) */
    int now_clients = s_clients;
    if ((now_clients > 0) != (shown_clients > 0) || shown_clients < 0) {
      led_update();
      shown_clients = now_clients;
    }
    if (++tick < 10) {   /* estado cada 5 s */
      continue;
    }
    tick = 0;

    memset(&list, 0, sizeof(list));
    memset(&ips, 0, sizeof(ips));
    esp_wifi_ap_get_sta_list(&list);
    esp_wifi_ap_get_sta_list_with_ip(&list, &ips);

    int n = snprintf(buf, sizeof(buf),
                     "{\"device\":\"ROUTER\",\"ssid\":\"%s\",\"channel\":%d,"
                     "\"dtim\":%d,\"beacon_tu\":%d,\"ax\":%s,\"uptime_ms\":%lld,"
                     "\"clients\":[",
                     CONFIG_WIFI_SSID, CONFIG_ROUTER_CHANNEL, CONFIG_ROUTER_DTIM,
                     CONFIG_ROUTER_BEACON_TU, s_ax ? "true" : "false",
                     (long long)(esp_timer_get_time() / 1000));
    for (int i = 0; i < list.num && n < (int)sizeof(buf) - 120; i++) {
      const wifi_sta_info_t *s = &list.sta[i];
      esp_ip4_addr_t ip = {0};
      if (i < ips.num) {
        ip = ips.sta[i].ip;
      }
      n += snprintf(buf + n, sizeof(buf) - n,
                    "%s{\"mac\":\"" MACSTR "\",\"ip\":\"" IPSTR
                    "\",\"rssi\":%d,\"ax\":%s,\"n\":%s}",
                    i ? "," : "", MAC2STR(s->mac), IP2STR(&ip), s->rssi,
                    s->phy_11ax ? "true" : "false",
                    s->phy_11n ? "true" : "false");
    }
    n += snprintf(buf + n, sizeof(buf) - n, "]}");
    sendto(sock, buf, n, 0, (struct sockaddr *)&dst, sizeof(dst));
    ESP_LOGI(TAG, "Estado: %d cliente(s)", list.num);
  }
}

void app_main(void) {
  esp_err_t ret = nvs_flash_init();
  if (ret == ESP_ERR_NVS_NO_FREE_PAGES ||
      ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
    ESP_ERROR_CHECK(nvs_flash_erase());
    ret = nvs_flash_init();
  }
  ESP_ERROR_CHECK(ret);

  /* Si la placa se reinicia sola, aquí se ve por qué (p. ej. 4 = PANIC) */
  ESP_LOGI(TAG, "Arranque · motivo del último reinicio: %d", (int)esp_reset_reason());

  led_show(30, 30, 30); /* blanco: arrancando */
  softap_start();
  xTaskCreate(status_task, "status", 6144, NULL, 4, NULL);   /* pone el LED cian/verde */
}
