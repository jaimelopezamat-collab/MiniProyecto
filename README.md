# Mini proyecto: Optimización energética Wi-Fi 6 con TWT — ESP32-C6

Mide cuánta energía ahorra **Individual TWT (iTWT)** de Wi-Fi 6 frente al ahorro
clásico por **DTIM (Modem-sleep)**, y cuánta latencia cuesta a cambio, en un nodo que
envía telemetría UDP periódica. Plan de la práctica: `docs/Plan_Practica1_TWT.docx`.

**Para empezar: doble clic en `Panel.bat`.** Todo se hace desde el panel.

## Estructura

```
MiniProyecto_Wifi/
├── Panel.bat                 ← abre el panel
├── README.md · requirements.txt
├── firmware/
│   ├── estacion/             ← placa MEDIDA: 5 modos, telemetría, corriente estimada
│   └── router/               ← placa ROUTER: crea la red Wi-Fi «TWT_Lab_C6»
├── tools/                    ← código del panel y del informe
│   └── datos_informe.json    ← nombres y grupo que salen en la cabecera (opcional)
├── informes/                 ← SOLO los informes que crea el panel
│   ├── Informe_01/
│   │   ├── Informe_01_datos.pdf  ← informe de DATOS (tablas, gráficas, capturas…)
│   │   ├── capturas/         ← capturas del panel de ese informe
│   │   └── resultados/       ← medidas (CSV, se abren con Excel) y configuración
│   └── Informe_02/ …
└── docs/
    ├── Plan_Practica1_TWT.docx
    └── Metodologia_de_medida.pdf ← por qué y cómo se mide cada dato (base del informe formal)
```

## Los 5 modos (placa medida)

| # | Modo | Protocolo | Ahorro | LED al arrancar |
|---|------|-----------|--------|-----------------|
| 0 | `WIFI4_ACTIVO` | 802.11b/g/n | Ninguno | rojo |
| 1 | `WIFI4_MODEM_DTIM` | 802.11b/g/n | Modem-sleep DTIM + light-sleep | naranja |
| 2 | `WIFI6_ACTIVO` | 802.11ax | Ninguno | morado |
| 3 | `WIFI6_MODEM_DTIM` | 802.11ax | Modem-sleep DTIM + light-sleep | azul |
| 4 | `WIFI6_ITWT` | 802.11ax | iTWT ~5 s / ~20 ms + light-sleep | verde |

El LED se enciende con el color del modo mientras conecta y **se apaga al conectar**
(para no alterar el consumo). Rojo fijo = no conecta. Destello blanco = BOOT pulsado.
Placa router: LED cian = funcionando sin clientes, verde = con clientes.

## Resultados por intentos

Cada vez que pulsas «Medir los 5 modos» se guarda un intento nuevo: **Resultados 1, 2,
3…**, con una etiqueta automática:
- **Wi-Fi normal** (router comercial: permite probar TWT si el router lo admite), o
- **placa router** (si el panel recibe los mensajes de la placa router; modos 0–3, el
  modo 4 sale rechazado porque un ESP32-C6 en modo router no admite TWT),

más el nombre de la red y la hora. En la pestaña de resultados, «Ver» elige cuál mostrar.
«Crear informe» incluye todos los intentos y una comparación entre ellos.

## Uso

1. **Datos del Wi-Fi**: conecta el PC al Wi-Fi que vayas a usar y pulsa «Rellenar con mi
   Wi-Fi actual». (Para la placa router, la primera vez basta con grabarla: si el nombre
   está vacío usa «TWT_Lab_C6» / «practica1234»; luego conecta el PC a esa red.)
2. **Placas**: elige el puerto USB de la placa MEDIDA (la del medidor) y, si la usas, el
   de la placa ROUTER. El panel recuerda cuál es cuál. Pulsa «Grabar placa…».
3. **Después de grabar, pulsa RESET en la placa** (por el USB propio del ESP32-C6 se
   queda en modo grabación hasta un reinicio físico). El panel lo recuerda con un aviso.
4. **Medir**: pulsa «Medir los 5 modos». El panel cambia de modo, espera, te pide la
   lectura del medidor y hace 50 ping por modo. Se guarda como «Resultados N» y se
   recupera al volver a abrir el panel.
5. **Crear informe**: un solo botón. Crea `informes/Informe_NN/` con un **informe de
   datos** en PDF (configuración del ensayo, tablas, gráficas, distribución de cada ping,
   indicadores calculados, comprobaciones, capturas, fotos y datos sin procesar), las
   capturas y los resultados en CSV. No lleva explicaciones: para redactar el informe
   formal, la explicación de cada medida está en `docs/Metodologia_de_medida.pdf`.

Si una grabación falla con la placa dormida: mantén BOOT, pulsa RESET, suelta BOOT,
graba, y pulsa RESET al terminar.

## Medida de corriente

- **Medidor USB** (placa completa a 5 V), en serie con la placa medida. En los modos con
  ahorro la lectura salta o marca 0: pon a cero el contador de mAh, espera 3 min y
  calcula **mA = mAh × 20**. Se corrige con doble clic en la tabla.
- **Estimación del firmware** (solo el chip): la placa mide cuánto tiempo pasa dormida
  y calcula I ≈ %dormida·0,18 mA + %despierta·80 mA. No lee el medidor: es un cálculo.
  La diferencia con el medidor es el consumo fijo del resto de la placa.

## Requisitos

- **Abrir el panel y ver resultados:** solo Python 3. El tema visual y la librería USB
  van incluidos en `tools/vendor/`.
- **Grabar las placas:** además PlatformIO (`python -m pip install -r requirements.txt`);
  ESP-IDF 6.1 lo descarga PlatformIO la primera vez.
