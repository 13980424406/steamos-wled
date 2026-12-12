# Windows 独立版（不含 Steam 功能）

本目录是对原项目的**增量** Windows 移植，不修改任何原有文件。这里没有
内核模块、没有 `valve-leds` sysfs 设备，也没有 Steam 启动器/伪装；只保留
Windows 上仍然有意义的灯光功能。

保留的能力：

- WLED 实时 UDP 输出（DNRGB）与 USB 串口输出（Adalight/JSON）
- 通知/成就/开机/关机 overlay（通过本机事件通道触发）
- 基于 WASAPI loopback 的音频律动
- CPU/GPU 温度 overlay
- 原版 Tk 配置管理器（通过 Windows 适配层复用）

## 环境要求

- Windows 10/11
- Python 3.10+，使用 [python.org](https://www.python.org/) 安装包（自带 Tkinter）
- 可选：局域网 WLED 控制器、USB 串口灯带控制器
- 可选 Python 包（安装器会尝试安装）：`pyserial`、`soundcard`、`numpy`

不需要管理员权限：按当前用户安装，并用“登录时”计划任务启动。

## 安装

在仓库根目录执行：

```powershell
powershell -ExecutionPolicy Bypass -File windows\install.ps1 `
    -WledHost 192.168.1.50 -NumLeds 17 -OutputMode wled
```

常用参数：

| 参数 | 说明 |
| --- | --- |
| `-InstallDir` | 安装目录（默认 `%LOCALAPPDATA%\steamos-wled`） |
| `-WledHost` / `-WledPort` | WLED 地址与实时 UDP 端口 |
| `-OutputMode wled\|usb\|both` | 输出方式 |
| `-UsbDevice COM3` / `-UsbBaud` / `-UsbProtocol` | USB 串口设置 |
| `-NumLeds` | 实际灯珠数量（1-256） |
| `-EnableAudio` | 安装后默认开启音频 overlay |
| `-SkipDeps` | 跳过 `pip install`（音频/USB 在补装依赖前不可用） |
| `-NoAutostart` | 不创建登录计划任务 |
| `-NoStart` | 安装后不立即启动 bridge |

文件位置：

- `%LOCALAPPDATA%\steamos-wled\`：程序与独立 venv
- `%APPDATA%\steamos-wled\steamos-wled.conf`：配置
- `%APPDATA%\steamos-wled\logs\bridge.log`：日志
- `%APPDATA%\steamos-wled\bridge.pid`：运行中的进程号

从开始菜单打开 **SteamOS WLED Settings** 修改设置。“保存并应用”会写入
配置并重启计划任务；窗口底部实时预览会轮询 `127.0.0.1:21325`。

## 事件通道

Linux 使用 `AF_UNIX` 数据报；Windows 改为仅绑定回环地址的 UDP
`127.0.0.1:21325`，协议不变：

```powershell
python windows\tools\event.py ping
python windows\tools\event.py notification 3.0
python windows\tools\event.py achievement 255,215,0 5
python windows\tools\event.py config audio_mode=spectrum
python windows\tools\event.py clear
```

可用 `STEAMOS_WLED_EVENT_PORT` 修改端口。该端口只监听回环地址。

## 卸载

```powershell
powershell -ExecutionPolicy Bypass -File windows\uninstall.ps1
```

命令行卸载前请先关闭设置管理器。加 `-RemoveConfig` 可同时删除配置与日志。管理器里的“卸载”按钮执行相同
操作，并在窗口关闭后再删除程序目录。

## 测试

```powershell
powershell -ExecutionPolicy Bypass -File windows\run_tests.ps1
```

该脚本先编译 `windows/`、运行 `windows/tests`。加 `-WithRegression`
可再运行原有的 bridge/tools/manager 测试；这些通常由 Linux 任务覆盖，
其中部分只适用于 POSIX。Linux 上可运行可移植部分：

```sh
python3 -m unittest discover -s windows/tests -t .
```

## 实现说明

- `windows/common.py` 把仓库根目录与 `bridge/` 加入 `sys.path`；原模块只
  被 import，不被修改。
- `win_events.py` 子类化原事件服务，只替换传输层。
- `win_audio.py` 子类化原 `AudioMonitor`，把 WASAPI loopback 的 48 kHz
  单声道 s16 喂给父类 `feed()`；频谱/节拍分析全部复用。每个采集线程自己
  初始化 COM（COM 按线程生效，而 soundcard 只在 import 时初始化一次），
  loopback 设备按 id 匹配，因此设置变更重建线程后仍能继续采集。
- `win_serial.py` 把 pyserial 发送器注入原 `UsbSerialOutput`，复用原编码器。
- `win_state.py` 把 Windows 温度读取器注入原 `TemperatureMonitor`。
- `win_manager.py` 导入原 Tk 管理器，修补平台常量/函数后子类化，仅重写
  状态、预览与特权调用。
- `win_admin.py` 运行时替换原 helper 的 4 个平台函数，复用其完整 CLI。

限制：

- 没有 Steam 设置界面、Steam 自启动或 os-release 伪装。
- 没有系统通知与睡眠/唤醒监听；请用事件通道触发。
- 音频采集运行在交互式用户会话中（有意为之）。
- CPU 温度依赖 LibreHardwareMonitor/OpenHardwareMonitor 或 ACPI 热区；
  否则只有 `nvidia-smi` 可读的 GPU 温度。
