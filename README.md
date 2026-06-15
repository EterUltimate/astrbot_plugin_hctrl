# astrbot_plugin_hctrl

AstrBot ESP32 硬件控制插件，通过 HTTP REST API 与 ESP32 通信，实现远程 GPIO、PWM、ADC 和传感器控制。

## 功能

- **设备状态查询** - 查看 ESP32 运行时间、内存、WiFi 信号等
- **GPIO 数字控制** - 设置/读取数字引脚高低电平
- **PWM 输出** - 控制电机、LED 亮度等
- **ADC 模拟输入** - 读取模拟传感器数据
- **传感器读取** - 支持 DHT22、BMP280 等常见传感器
- **批量控制** - 一次控制多个 GPIO
- **远程重启** - 重启 ESP32 设备

## 安装

1. 将本插件放入 AstrBot 的 `data/plugins/` 目录
2. 在 AstrBot WebUI 的插件管理中重载插件
3. 在插件配置中设置 ESP32 的 HTTP API 地址

## 配置

| 配置项 | 说明 | 默认值 |
|--------|------|--------|
| `esp32_base_url` | ESP32 HTTP API 地址 | `http://192.168.1.100` |
| `timeout` | HTTP 请求超时(秒) | `5` |

## 指令

| 指令 | 说明 | 示例 |
|------|------|------|
| `hctrl_status` | 查询设备状态 | `hctrl_status` |
| `hctrl_pin <pin> <0\|1>` | 设置数字输出 | `hctrl_pin 2 1` |
| `hctrl_read <pin>` | 读取数字输入 | `hctrl_read 4` |
| `hctrl_pwm <pin> <duty> [freq]` | PWM 输出 | `hctrl_pwm 15 128 1000` |
| `hctrl_adc <pin>` | 读取 ADC | `hctrl_adc 34` |
| `hctrl_sensor [type]` | 读取传感器 | `hctrl_sensor dht22` |
| `hctrl_batch <json>` | 批量控制 | `hctrl_batch {"pins":[{"pin":2,"value":1}]}` |
| `hctrl_reboot` | 远程重启 | `hctrl_reboot` |
| `hctrl_help` | 显示帮助 | `hctrl_help` |

## ESP32 固件要求

ESP32 需要运行支持以下 REST API 的固件：

- `GET /api/status` - 返回设备状态
- `POST /api/gpio/digital` - 设置数字输出 (`{"pin": int, "value": 0/1}`)
- `GET /api/gpio/digital/<pin>` - 读取数字输入
- `POST /api/gpio/pwm` - 设置 PWM (`{"pin": int, "duty": 0-255, "frequency": int}`)
- `GET /api/gpio/adc/<pin>` - 读取 ADC
- `GET /api/sensor/<type>` - 读取传感器
- `POST /api/gpio/batch` - 批量 GPIO 控制
- `POST /api/system/reboot` - 重启设备

## 依赖

- `httpx>=0.27.0`
