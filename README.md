# Práctica 1: Optimización Energética Wi-Fi 6 con TWT — ESP32-C6

## Estructura del proyecto

```
MiniProyecto/
├── platformio.ini            ← Configuración PlatformIO
├── sdkconfig.defaults        ← Config SDK (Wi-Fi 6, PM, etc.)
├── src/
│   ├── main.c                ← Firmware principal
│   ├── CMakeLists.txt        ← Build del componente
│   └── Kconfig.projbuild     ← Opciones de menuconfig
├── tools/
│   ├── udp_server.py         ← Servidor UDP (PC)
│   └── ping_measure.py       ← Medidor de RTT (PC)
└── README.md
```

## Requisitos

- **Hardware**: ESP32-C6-DevKitM-1
- **AP Wi-Fi 6**: Router con soporte 802.11ax y TWT habilitado
- **PC**: Con Python 3 para los scripts de medición
- **Medición de corriente**: Resistencia shunt (1–10 Ω) o multímetro en serie

## Configuración rápida

### 1. Ajustar credenciales Wi-Fi

Editar `src/main.c` o usar menuconfig:

```bash
pio run -t menuconfig
```

Navegar a **Práctica TWT Configuration** y cambiar:
- `WiFi SSID` → SSID de tu AP Wi-Fi 6
- `WiFi Password` → Contraseña
- `UDP Server IP` → IP del PC
- `UDP Server Port` → 5005

### 2. Compilar y flashear

```bash
pio run -t upload -t monitor
```

### 3. Iniciar el servidor UDP en el PC

```bash
cd tools
python3 udp_server.py 5005
```

## Conexión de GPIOs para selección de modo

| GPIO4 | GPIO5 | Modo         |
|-------|-------|--------------|
| LOW   | LOW   | **ACTIVO**       |
| HIGH  | LOW   | **MODEM-SLEEP**  |
| LOW   | HIGH  | **TWT**          |

Conectar los pines GPIO4 y GPIO5 a 3.3V mediante un interruptor o jumper.
Los pines tienen pull-down interno activado (por defecto = LOW = modo ACTIVO).

## Medición de corriente

### Método shunt

1. Cortar la alimentación VCC de la placa
2. Colocar una resistencia shunt (ej. 1 Ω) en serie entre la fuente y VCC
3. Medir la caída de tensión con un osciloscopio o multímetro
4. I = V / R

### Método multímetro

1. Poner el multímetro en modo mA (corriente continua)
2. Conectar en serie entre la fuente USB y la placa
3. Anotar los valores en cada modo

### Valores esperados (orientativos)

| Modo         | Corriente media | Notas                           |
|-------------|----------------|----------------------------------|
| Activo       | ~120–160 mA    | Wi-Fi siempre transmitiendo      |
| Modem-sleep  | ~15–30 mA      | Despierta cada DTIM beacon       |
| TWT          | ~1–5 mA        | Solo despierta cada ~5 s × 20 ms |

## Medición de latencia (RTT)

```bash
cd tools
python3 ping_measure.py <IP_del_ESP32> 50 1
```

El script guía paso a paso la medición en cada modo y genera:
- Tabla comparativa por consola
- Archivo CSV con todos los RTTs individuales

### Valores esperados (orientativos)

| Modo         | RTT medio (ms) | Notas                           |
|-------------|----------------|----------------------------------|
| Activo       | 1–5 ms         | Respuesta inmediata              |
| Modem-sleep  | 5–100 ms       | Depende del intervalo DTIM       |
| TWT          | 100–5000 ms    | Puede no responder entre ventanas |
