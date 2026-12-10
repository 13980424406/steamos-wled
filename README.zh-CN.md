# steamos-wled

[English](README.md) | 简体中文

本项目用 WLED、USB 或双路输出驱动 DIY 灯带，可支持 1–256 颗 LED。
在非 SteamOS 系统上，通过兼容启动器启动 Steam 时，Steam 会以为自己运行在
Steam Machine 使用的 SteamOS 上，这样自带的灯光设置就能控制灯带。这个处理
只影响 Steam，不会修改系统真实的 `/etc/os-release` 文件。

灯带驱动改编自 Valve 的 Steam Machine 驱动
（`evlaV/linux-integration` 中的 `drivers/leds/rgb/leds-valve.c`），
属于衍生作品，并非独立重写。详情请见下文“许可证与致谢”。

## 快速上手

在克隆的项目目录中，不带选项运行安装器即可逐项配置：

```sh
sudo ./install.sh
```

在交互式终端中，安装器会按顺序询问：

1. 输出方式：`wled`、`usb` 或 `both`。
2. WLED 地址：先读取已有配置，再用 mDNS 和本地网段扫描查找，每个结果都会
   通过 `/json/info` 校验；也可以手动输入。
3. 若选择 WLED，询问 UDP 端口。
4. 若选择 USB，询问设备、波特率和协议。
5. 物理 LED 数量。
6. 在非 SteamOS 系统上，询问是否启用 Steam 桌面自启动。

每项都可按 Enter 接受显示的默认值。**重装时所有默认值都取自现有的
`/etc/steamos-wled.conf`**，因此一路回车即可复现当前可用的配置，不会被打回
内置默认值。在写入任何文件之前，安装器会打印最终生效的配置（包括继承来的
值、WLED 可达性检查结果和自启动选择）并要求确认。

> **权限提示：** 当前安装的 udev 规则允许本机所有用户写入 LED 控制属性。
> 在多人共用的系统上安装前，请先阅读[默认权限](#默认权限)说明。

## 本文导航

- [快速上手](#快速上手)
- [仓库结构](#仓库结构)
- [工作原理](#工作原理)
- [事件叠加层](#事件叠加层)
- [一键安装与配置](#一键安装)
- [验证安装](#验证安装)
- [构建内核模块](#手动构建内核模块)
- [运行、测试与排错](#运行桥接程序)
- [技术记录](#技术记录)
- [许可证](#许可证与致谢)

## 仓库结构

```
steamos-wled/
├── install.sh                  # 一键安装
├── uninstall.sh                # 卸载并恢复安装前备份
├── load-module.sh              # 服务启动时按需构建并 insmod
├── steamos-wled.service
├── kernel/                      # 内核模块、Kbuild 和 udev 规则
├── manager/                     # 中英文桌面设置与卸载界面
├── lib/                         # 发行版检测、WLED 自动发现和设置校验
├── tests/                       # 安装器及内核构建布局测试
├── bridge/                      # 灯带桥接、叠加层仲裁与事件来源
├── spoof/                       # 仅对 Steam 呈现 SteamOS 身份
└── tools/                       # 帧流与事件诊断工具
```

## 许可证与致谢

`kernel/steamos_wled.c` 与其改编来源一样采用 GPL-2.0+。
`led-class-multicolor` 注册逻辑以及自定义 sysfs 属性组的结构
（`effect`、`delay`、`breath_*`、`patrol_num`、`color_shift`、
`brightness_scale`、`enabled`）直接改编自：

> `drivers/leds/rgb/leds-valve.c`，“Valve LEDs driver”  
> Copyright (C) 2025 Valve Corporation  
> 作者：Robert Beckett \<bob.beckett@collabora.com\>  
> https://github.com/evlaV/linux-integration（GPL-2.0+）

本仓库的正式许可证及第三方代码归属也可参阅 [LICENSE](LICENSE)。

本项目原创部分主要是由用户空间提供支持的帧缓冲区、misc 字符设备、
通信格式以及 `steamos_wled_bridge.py`。这些部分在真实硬件驱动中没有
对应实现，因为 Valve 的驱动是通过 I/O 端口与 EC 通信。

## 工作原理

```
sysfs LED 控制属性
      │ 写入状态
      ▼
内核模块 ──帧数据──> /dev/steamos_wled
                         │ read()
                         ▼
                    桥接程序
                      ├── 灯效渲染器（Steam 效果）
                      ├── 叠加层仲裁（事件、温度、音频）
                      ├── UDP DNRGB ──> WLED
                      └── USB 串口 ───> 控制器
```

项目会把每颗灯注册成 Linux 可以控制的设备，并沿用 Valve 驱动使用的
`valve-leds[N]` 名称，让 Steam 能找到它们。灯光数据随后交给桥接程序，
再由桥接程序发送到 WLED 或 USB 控制器。

**简单来说：兼容启动器启动 Steam 时，会让 Steam 客户端以为自己运行在
Steam Machine 使用的 SteamOS 上。**这样才能使用 Steam 自带的灯光设置。
这个处理只影响通过兼容启动器启动的 Steam，不会改写系统实际的
`/etc/os-release` 文件。在 Bazzite 等非 SteamOS 系统上，即使灯带驱动
已经正常工作，Steam 默认也不会控制灯带；通过兼容启动器启动后，灯效选择
和逐灯调色才会生效。

内核模块负责接收灯光状态并交给桥接程序；桥接程序负责生成灯效并把数据
发往 WLED 或 USB 控制器。网络通信和动画都由桥接程序处理。

### 数据格式

`kernel/steamos_wled.h` 定义了完整结构。每次从 `/dev/steamos_wled`
读取时会得到一帧：8 字节头部（`enabled`、`effect_index`、`delay`、
`breath_offset`、`breath_level`、`patrol_num`、`color_shift`、
`brightness_scale`），再跟随 2 字节小端序的 `num_leds`，以及
`num_leds * 3` 字节的 RGB 数据。`manual` 和 `normal` 会直接透传这些颜色；
`breath` 和 `patrol` 将其作为每颗 LED 的基础颜色，`rainbow` 则自行生成颜色。

灯珠数也可以从 `/sys/module/steamos_wled/parameters/num_leds` 单独读取。
桥接程序会在打开字符设备之前读取它，以正确设置帧缓冲区大小。

### 哪些效果是原生的，哪些是近似实现

`effect_index` 和 `delay`、`patrol_num`、`breath_offset`、
`breath_level`、`color_shift` 等参数的名称和结构与真实驱动一致；
但 `patrol`、`breath`、`rainbow`、`demo` 的具体曲线很可能是在 Valve EC
固件的机器码中实现的。

- **`manual`** 是精确透传：写入单颗 LED 的 `brightness` 或
  `multi_intensity` 的值会原样从另一端输出。
- **`patrol`、`breath`、`rainbow`** 是本项目在
  `steamos_wled_bridge.py` 中重新实现的效果，参考 Valve 宣传图片并依据
  参数名称调整，目标是视觉效果接近，不保证与原固件逐字节一致。它们会
  使用 Steam 写入的各灯颜色；只有尚未设置颜色时才使用预设颜色。
- **`factory`、`demo`** 尚未实现。桥接程序会记录警告并关闭输出；目前
  没有足够参考来确定这些效果的具体表现。

`delay` 的方向和范围已通过 Steam 速度滑块、`dmesg` 以及
`leds-valve.c` 交叉确认：

- 原生范围是 **0 到 20**。Steam UI 中看到的 1–100 数值应是客户端侧的
  “Speed” 百分比，写 sysfs 前会缩放到原生范围。
- 内核会拒绝超出 0–20 的 `delay`，其他 byte 类型效果参数也不能超过
  255，避免无效数值在用户空间帧头中被静默截断。
- `patrol` 和 `rainbow` 的 `delay` 越大，速度越慢。真实硬件上的
  `breath` 则相反；本项目为了不同效果操作一致，统一采用前一种方向。
- 桥接程序用 0–20 范围内的线性插值映射速度/周期
  （`linear_from_delay()`），而不是 `speed = k / delay`，避免滑块变化
  集中在某一端。

### Steam 设置界面提供哪些灯效

内核 `effect` 属性接受下列名称，但 Steam 的“设置 > 自定义”面板只提供
四种效果和关闭选项：

| Steam 界面名称 | 写入的 `effect` 值 |
| --- | --- |
| 纯色 | `normal` |
| 呼吸 | `breath` |
| 彩虹 | `rainbow` |
| 巡逻 | `patrol` |
| 关闭/取消 | `off` |

该列表是 Steam 客户端中的固定列表，不是根据 `effect_index` 自动生成的。
`factory` 和 `demo` 是内部/OEM 状态；`manual` 是客户端逐灯写颜色时使用
的模式，不会作为用户可选效果出现。Steam UI 以外的额外效果需要由桥接程序
提供。

### 下载进度灯效

下载进度条不是一个 `effect` 值，接口中也没有单独的进度数字。Steam 会切换
自己的 LED 管理模式（`SetManagerMode` 的 `2` 表示空闲、`3` 表示下载、
`4` 表示自定义），然后在下载期间以 `manual` 模式逐颗写入 LED 颜色，
让亮起的灯珠沿灯带移动。

- 内核模块和桥接程序不需要单独处理下载进度；逐灯写入会变成普通的
  `manual` 帧。桥接程序会在短暂且有上限的时间窗内合并连续逐灯写入，
  输出每个突发中的最新状态以减少中间帧闪烁，同时保留输入帧率统计。
- 是否触发下载灯效由 Steam 客户端决定。如果客户端没有进入下载模式，
  它就不会写入，桥接程序也没有帧可转发。目前，Steam 只有识别到自己运行在
  SteamOS 上，才会开放自定义灯效面板。下载灯效是在真实 Steam Machine 上
  观察到的，尚未在所有硬件上验证，也不能由桥接程序主动开启。

如果下载时灯带没有进度显示，关键是确认 Steam 有没有写入帧。可以看桥接
程序日志，或使用下文的 `tools/led_watch.py`。

### 灯带与指示灯：为什么是 17 而不是 18

Steam Machine 有一条 17 颗像素的 **Light Bar（灯带）**，以及电源键位置一颗
独立的彩色 **Indicator LED（指示灯）**。Valve 的
[Steam Machine LED 参考文档](https://help.steampowered.com/en/faqs/view/6945-03B8-1EC9-0237)
将两者分别描述：例如接通交流电后灯带熄灭、指示灯白色呼吸；在正常状态下
指示灯可以是白色或蓝色，故障时会变红。指示灯有独立于可自定义灯带的状态行为。

上游 `leds-valve.c` 驱动也明确区分两者：`VALVE_NUM_LEDS` 是 17，驱动只注册
`valve-leds[0..16]`。驱动还定义了独立的 `VALVE_PORT_BRIGHTNESS_PWRBTN`
寄存器和 `VALVE_BRIGHTNESS_CTRL_PWRBTN_BIT`，但不会写入它们。这些定义并不
构成本项目可用的指示灯控制接口。

因此，18 是两类灯的总数，不是 18 颗可寻址灯带像素。本项目只暴露和驱动
17 颗逻辑灯带 LED。现有公开驱动接口没有提供指示灯控制方式，所以本项目
不会尝试控制它。仓库历史也反映了这一区别：最初版本使用 18，之后对照上游
驱动将默认值改为 17。

## 事件叠加层

系统事件可以临时接管灯带，结束后立刻把控制权交回 Steam。这里刻意区分两类
叠加层：

| 类型 | 成员 | 持续时长 | 是否接管 Steam |
| --- | --- | --- | --- |
| 事件型 | 启动、关机、休眠、唤醒、成就、通知 | 1–5 秒 | 是，结束后回放最新 Steam 帧 |
| 状态型 | 温度、音频 | 数秒到数小时 | 默认接管（`preempt`） |

温度和音频是**电平**而不是事件：CPU 会整局游戏保持高温，只要有声音音频层就应
持续。因此两者都带滞回（默认 3 °C）和释放延时（温度 2 秒，音频静音后
0.8 秒），避免读数在阈值附近抖动导致灯带闪烁。

优先级从高到低：

1. 关机 / 休眠 / 唤醒
2. 成就
3. 通知
4. 启动动画与用户手动触发
5. 温度，其次音频
6. Steam

同一时刻只画一个状态型叠加：温度优先于音频，CPU 一热就换成温度条，温度
释放后音频条会自动回来。

事件永远优先；事件结束后，仍然成立的状态型叠加会自动恢复。最新 Steam 帧
始终保存在内存中，所以释放叠加不会回放过期画面。

事件型叠加不受 Steam 的“关闭”状态抑制：即使 Steam 已关闭灯效，通知和成就
仍会闪烁，因为它们来自系统而不是 Steam。

休眠或关机淡出结束后，灯带会**保持熄灭**：直到收到唤醒/启动事件，或 Steam
在 1.5 秒宽限期之后重新输出帧才恢复（避免 D-Bus 事件丢失导致灯带一直黑到
服务重启）。唤醒扫入使用独立的 `resume_color`，与启动颜色互不影响。

`overlay_mode` 决定状态型叠加如何与 Steam 共存：

| `overlay_mode` | 行为 |
| --- | --- |
| `preempt`（默认） | 温度/音频激活时独占整条灯带 |
| `blend` | 按 `overlay_blend`（0–1）与 Steam 混合 |
| `idle_only` | 仅当 Steam 超过 `overlay_idle_after` 秒没有输出时显示 |
| `off` | 关闭全部叠加层 |

使用默认 `preempt` 时，CPU 高于 `temp_threshold_warm` 或有声音期间，Steam 的
呼吸/彩虹效果不可见，这是有意的取舍。若更希望保留 Steam 效果，可以降低阈值、
用 `temp_indicator_leds` 只点亮少量灯珠，或改为 `blend`/`idle_only`。桌面
管理器提供同样的四种模式。

`overlay_blend` 是逐灯珠、逐通道的线性交叉淡化：
`out = steam + (overlay − steam) × 比例`，所以 `0.5` 是两层**都变暗**，而不是
二选一。只有 `blend` 会读它，因此管理器在其余三种策略下把该输入框灰显。

### 屏蔽 Steam 自己的画面

Steam 选中的灯效和下载进度条会一直在音频层底下送来，音频层一释放
（`audio_release` 之后，或机器安静时）就会露出来。音频标签页主开关那一行有
两个开关决定是否允许：

| 配置键 | 管理器标签 | 屏蔽的对象 |
| --- | --- | --- |
| `hide_steam_effect` | 屏蔽 Steam 灯效 | Steam 设置里选的灯效（呼吸、彩虹等） |
| `hide_download_progress` | 屏蔽下载进度灯效 | Steam 下载时自己绘制的进度条 |

两者默认都是 `false`；都打开后，没有音频时灯带就是黑的。两种画面靠**帧的
写法**区分，不需要额外设置：Steam 设置颜色只写一次、动画交给渲染器，而下载
进度条是**连续重绘**的，所以 100 ms 内至少 3 帧才算“下载在重绘”。音频层关闭
或策略为 `off` 时两个开关都不起作用——没有东西会盖住那块黑色替身，灯带会真正
黑掉。

### 触发事件

桥接程序监听本地 UNIX 数据报套接字
（`/run/steamos-wled/events.sock`，权限 `0666`），每条数据报一条命令：

```sh
python3 tools/led_event.py achievement
python3 tools/led_event.py notification 0,120,255 2.5
python3 tools/led_event.py suspend
python3 tools/led_event.py status    # 打印当前接管灯带的层
python3 tools/led_event.py preview   # 灯带上当前这一帧（JSON）
python3 tools/led_event.py clear     # 取消待显示的事件层
```

`tools/led_event.py` 是源码目录中的工具，不会被安装；其他进程也可以直接写
套接字：

```sh
printf 'achievement' | socat - UNIX-SENDTO:/run/steamos-wled/events.sock
```

游戏模式或 Decky 插件应使用这种方式：不需要 D-Bus、不需要用户会话总线，也
不依赖第三方 Python 包。

### 自动事件来源

安装了 `python-dbus` 和 PyGObject 时，桥接程序会自动再启动两个来源；缺失时
只记录一行日志并继续运行：

- 会话总线 `org.freedesktop.Notifications` 信号，默认只处理
  `desktop-entry`/应用名包含 Steam 的通知（`notify_only_steam`）。成就文案按
  Steam 支持的多语言识别，不只匹配英文；
- systemd-logind 的 `PrepareForSleep`，用于休眠和唤醒动画。

即使两者都不可用，事件套接字仍能提供全部事件，因此该功能不依赖桌面环境。
服务收到 `SIGTERM` 时会先播放关机动画再退出；`wled_power_control = true`
会在启动和关机时通过 HTTP 开关 WLED。

### 温度与音频

`temp_overlay` 每 2 秒读取 `/sys/class/thermal/thermal_zone*/temp`、
`/sys/class/drm/card*/device/hwmon/hwmon*/temp1_input` 和 `nvidia-smi`。
`temp_indicator_leds` 可把指示限制在前 N 颗灯珠（`0` 表示整条），
`temp_threshold_warm`/`temp_threshold_hot` 是两个颜色台阶，`temp_hysteresis`
是阈值处的死区（°C），避免读数在阈值上来回抖动导致颜色闪烁，`temp_release`
是降温后延迟多久才把灯带交回 Steam（秒），因此颜色不会因为一次
瞬时降温就闪没。这两个时间参数在 **温度** 标签页里，和其余温度项放在一起。

`audio_overlay` 通过 `pw-record` 捕获默认 PipeWire 输出，提供四种显示方式
（`audio_mode`）：

| `audio_mode` | 显示内容 |
| --- | --- |
| `gradient`（默认） | 随电平推进的灯条，颜色由低到高 |
| `solid` | 单一颜色，点亮长度随电平变化 |
| `pulse` | 单一颜色，整条随电平呼吸 |
| `spectrum` | 16 个对数频段铺满灯带，颜色对应音高 |
| `bass` | 低音炮效果：低频一响整条全亮，两拍之间全灭 |

三个颜色键决定灯带用什么颜色，管理器的**音频 → 常规**页可以直接改（色块 +
「选色…」，取色后立即生效）：

| 配置键 | 管理器标签 | 哪些模式读它 |
| --- | --- | --- |
| `audio_color_low` | 低位色 | `gradient`；`spectrum` 且配色=按频率渐变 |
| `audio_color_high` | 高位色 | 同上（渐变的高电平端） |
| `audio_solid_color` | 主色 | `solid`、`pulse`、`bass` |

格式仍是配置文件里的 `R,G,B`（0–255），越界会被拒绝而不是静默截断。模式用不到
的颜色在界面上变灰，例如选 `bass` 时两个渐变端灰掉、只有主色可改。

`bass` 只看低频（120 Hz 一阶低通，直接在时域测电平），把整条灯带当成一根
频闪条：低频强就砸亮、弱就全灭。每次击打时**两个量同时变化**——**点亮的灯珠
数量**（从一端或从中间向两侧铺开，跟随 `audio_direction`）与**亮度**（门控
阈值处 35%，满值 100%），所以底鼓是"整条砸满"，随后衰减时灯条**既变短也变暗**。
它还会拒绝"不是鼓"的声音：底鼓的能量集中在一两个频段、其余频段是空的，而
白噪音、雨声、风扇声会铺满所有频段，因此频谱越平，门控越关（实测频段对比度：
白/粉红噪音 0.06–0.18，棕噪音 0.23–0.36，音乐 0.46 以上）。地板是**自适应**的
——跟随低频的缓慢
包络，因此持续的低音或整段重低音段落不会把灯带长期钉在全亮：包络每
`audio_bass_adapt` 秒（默认 5）上升一个满量程，灯带就在这段时间内衰减到
全灭，下一次鼓点再猛地亮起。`audio_bass_threshold`（默认 0.25）是"比地板
高多少算全亮"，`audio_bass_release`（默认 0.12 秒）是每一下之后的余晖。
把 `audio_bass_adapt` 设为 0 可关闭自适应，改回绝对亮度。

`bass` 还**与音量无关**：低频会先对 3 秒的慢峰做归一化，所以同一首歌在任意
系统音量下看起来都一样。系统音量混音器里那条采集流就是本软件（现在叫
`steamos-wled`），把它拉小过去会直接改变 `bass` 的效果，如今不再需要为这个
模式单独调大音量。也因此 `audio_bass_threshold` 的含义是"相对最近峰值的
比例"（"高出地板 25% 即满亮"），而不是绝对电平。

`gradient` 与 `solid` 还有**峰值点**：一颗灯停在最近最高电平处，先保持
`audio_peak_hold` 秒（默认 0.35），再用 `audio_peak_fall` 秒（默认 3）沿灯条
滑回起点，**并且在这个过程中逐渐变暗**。只有在灯条本身亮着时才画它，因此全黑
的灯带里不会出现一颗游走的像素；它跟随灯条方向——`rtl` 时朝原点（右端）回落，
`center` 时**两侧对称**各点一颗并向中间回落。这两项在配置工具里只在此模式下
可调，其余模式下变灰。

**系统音量混音器里的两个条目。** 采集就是一条普通的 PipeWire 流，所以会和
浏览器/游戏并列显示：`Chromium`（或游戏）是要分析的**播放**流，`steamos-wled`
是本软件的**采集**流（以前显示为 `pw-cat._`，因为 `pw-record` 是 `pw-cat` 的
符号链接）。名字是采集进程命令行的一部分，**只有该进程重启后才生效**——更新
后请重启服务（`sudo systemctl restart steamos-wled`）；探针会打印它将要执行的
完整命令（`capture:` 行）便于核对。这条滑杆会缩放分析听到的一切：`bass` 模式、
节拍检测和噪声判断都对输入做了归一化，因此不受影响；而电平条（渐变/单色/呼吸）
与频谱条仍然跟随绝对电平（它们就是电平表）。采集偏小时应当放宽
`audio_level_floor` /
`audio_level_ceiling` 窗口，而不是凭感觉加音量——管理器实时灯带旁会显示实际的
输入电平（dBFS）。

**配方：鼓点驱动的整条全亮（DJ 效果）**——打开音频层、选 `bass`、定好闪光
颜色：

```sh
python3 tools/led_event.py config audio_overlay=true audio_mode=bass \
    audio_solid_color=255,255,255
python3 tools/led_event.py config audio_bass_threshold=0.25 \
    audio_bass_adapt=5 audio_bass_release=0.12
```

对应 `/etc/steamos-wled.conf`：

```ini
audio_overlay = true
audio_mode = bass
audio_solid_color = 255,255,255
beat_flash = false          ; 门控本身就是脉冲
audio_bass_threshold = 0.25
audio_bass_adapt = 5
audio_bass_release = 0.12
```

按这组值，128 BPM 四踩的曲子每一拍都会走一遍
1.0 → 0.8 → 0.6 → 0.4 → 0.2 → 全灭，然后下一拍再猛亮。想要更硬的频闪：
`audio_bass_release = 0.08`、`audio_bass_threshold = 0.2`、
`audio_bass_adapt = 4`；想柔和一点：`0.2 / 0.35 / 8`。请保持
`overlay_mode = preempt`（默认），并确认音乐走的是**默认输出**——捕获的
就是该 sink 的监听信号。

它的行为顺序是：

1. **低频在时域测量**（两级 120 Hz 一阶滤波、线性 RMS ×3，不用 dB 频谱），
   所以大声混音仍然留有底鼓的余量。
2. **拒绝噪声**（白/粉/棕噪音、雨声、风扇）：把低频能量占比与平滑后的频谱
   调性结合判断。
3. **门控与自适应地板比较**：低频强则全亮、弱则全灭；*持续*的低音会在
   `audio_bass_adapt` 秒内衰减到全灭，不会一直亮着。
4. **上升瞬时、下降指数**（`audio_bass_release`），所以每一下是"砸下再衰减"，
   像频闪而不是渐隐。
5. **灯条"变长"与"变亮"同时发生**（`audio_solid_color`）：点亮长度跟随门控，
   亮度从 35% 渐变到 100%，观感是一次砸满后收缩消失；节拍闪不会再叠加，
   因为门控本身就是脉冲。

它**完全不依赖 Steam**：只要声音到达默认输出——本地音乐、浏览器、视频
播放器、Steam 自身界面音——都会驱动音频层，Steam 未运行也照样工作，也不
经过 SteamOS 身份伪装。

`spectrum` 是纯 Python 实现的频谱分析（对抽取后的信号做 Goertzel 滤波器组，
不依赖 numpy），使用两种分辨率：低频段在 40 ms 窗口上分析（40 Hz 的分辨率
才能把底鼓和贝斯线分开），250 Hz 以上则在密集取点的 20 ms 窗口上分析，避免
某个音恰好落在两个探测点之间而消失。共 82 个探测点、16 个对数频段，每
20 ms 分块约 1.2 ms CPU（播放音乐时约占单核 6%）。

可调项参照 WLED 音频 usermod 的设计：

| 设置 | 作用 |
| --- | --- |
| `spectrum_gain`、`spectrum_gamma` | 灵敏度与响应曲线 |
| `spectrum_agc`（`off`/`normal`/`vivid`/`lazy`） | 自动增益：每个频段除以自身缓慢衰减的峰值，轻音乐也能铺满 |
| `spectrum_attack`、`spectrum_release` | 频谱柱的**频段平滑**：每个频段跟随上升/下落的快慢（0.05–1，越大越灵敏）；与峰值点无关 |
| `audio_palette`（`spectrum`/`hue`/`ratio`） | 配色：按频率固定渐变、低频驱动色相旋转（最"活"）、低/中/高混色 |
| `beat_flash`、`beat_sensitivity` | 检测到低频起始时整条短促提亮（时域低通信号上判断，不受 dB 饱和影响）；灵敏度决定"多小的上升算一拍"，**数值越大越灵敏** |
| `audio_noise_guard` | 节拍与低音门控的噪声抑制（1 默认，0 关闭） |
| `audio_level_floor`、`audio_level_ceiling` | 电平条的 dBFS 窗口（默认 −46…−6） |

`audio_noise_guard`、`audio_level_floor`/`audio_level_ceiling`、
`audio_threshold`、`spectrum_gain`/`spectrum_gamma` 以及三个低音炮参数
（`audio_bass_threshold`/`_adapt`/`_release`）都在 **音频** 标签页的 **高级**
面板里：它们是"看着 dBFS 读数调一次"的参数，而不是边放音乐边改的参数。这些控件同样跟随
显示模式——没选低音炮时三个低音参数变灰，其余同理——也都能像其它音频参数一样
实时试听。

**节拍闪亮到底做了什么。** 电平画面平时压在 **78% 亮度**（`BEAT_BASELINE`），
每检测到一次低频击打就推回 100%，并向白色轻推 20%（`BEAT_WHITE`），按
`exp(-t/0.18 s)` 衰减——肉眼看到的是 0.2 秒左右的"提亮"。之所以要压基线而不是
直接乘一个大于 1 的系数：渐变两端的纯绿 `(0,255,0)`、纯红 `(255,0,0)` 已经是
255，乘法会被截断，最该闪的两头反而完全不动（这是旧实现看起来"没反应"的主因）。
关掉「节拍闪亮」不会恢复满亮，基线一直存在，因此开关切换时亮度不跳变；低音炮
模式不叠加这一层，因为门控本身就是脉冲。

检测部分只认**低频的上升**：电平要高出近 100 ms 均值一定比例、通量超过自适应
阈值、低频确实有声（`BEAT_MIN_LEVEL`），并且距上一拍 ≥180 ms。`beat_sensitivity`
是**比例式**阈值：**数值越大越灵敏**。最严的一端 `1.05` 需要约 2 dB 的上升，
默认 `1.35` 约 1.8 dB，`3.0` 连 7% 的小台阶都算。压缩得很厉害、低频挤在一起
的混音在默认值下可能漏拍——往上调到 `1.6`–`2.0`；反过来每个镲片都闪时，
往 `1.1` 方向降低。

### 检验检测器本身

`tools/beat_accuracy.py` 会拿“鼓点时间完全已知”的合成音轨跑真实的整条分析
链路，把“像随机闪”换成数字。分两组：合成极端场景，以及真实曲风节奏
（house、techno、trance、dubstep、drum&bass、boom-bap、reggaeton、3/4 华尔兹、
摇滚、小音量母带、削波母带、lo-fi、环境音、稀疏单响）。

```sh
python3 tools/beat_accuracy.py                  # 合成极端场景
python3 tools/beat_accuracy.py --grooves        # 曲风节奏
python3 tools/beat_accuracy.py --all --verbose  # 两组都跑，列出每次漏检
python3 tools/beat_accuracy.py --bpm 128
python3 tools/beat_accuracy.py --noise-guard 0  # 看另一种取舍
```

标注的是**低频击打**（底鼓 + 反拍贝斯音）；落在小军鼓上的检出单独统计——由
次低频驱动的灯带本来就看不清军鼓。开头 150 ms 内的标注与检出都不计分（捕获
总要有个起点，且首拍没有历史可依）。

一次击打还必须明显高出低频自身的近期均值（最近 100 ms 的 1.25 倍）。这条规则
是为了不让**持续音**被当成连击：一个持续 60 Hz 正弦的 20 ms 分块 RMS 会有约
18% 的起伏（每块 1.2 个周期，相位不同），没有这条规则时检测器会以不应期上限
触发——长音或管风琴踏板上达到 5.5 次/秒。实测长音为 1.03–1.09，真实击打从不
低于 1.41。

当前结果：**33 个场景全部 100%/100%**，平均时间误差 −8…+4 ms，最差 47 ms：

```
kick 90..174 BPM          1.00/1.00     house 124          1.00/0.97
kick+bass 128             1.00/1.00     techno 132         1.00/1.00
kick+pad / +hats          1.00/1.00     trance 138         1.00/0.97
kick+noise 120            1.00/1.00     dubstep 半拍 140    1.00/1.00
full mix 128              1.00/1.00     drum&bass 174      1.00/1.00
kick 叠长音               1.00/1.00     boom-bap 90        1.00/1.00
环境音/50·60·82 Hz 长音/白/粉/棕噪音     0 次误报
小音量母带 120            1.00/1.00     reggaeton 92       1.00/0.95
削波母带 128              1.00/1.00     3/4 华尔兹 90       1.00/1.00
摇滚软底鼓 120            1.00/1.00     ambient beat 70    1.00/1.00
lo-fi 80 + 黑胶嘶声       召回 0.91 / 精确 0.77   ← 已知限制
```

唯一已知限制：稀疏底鼓压在**连续的黑胶嘶声/雨声**上时，召回仍有 91%，但少数
嘶声起伏也会闪——音乐级音量的噪声床与次低频线本就难以区分。若你要在这种底噪
上打碟，把 `audio_noise_guard` 设为 0（用 `--noise-guard 0` 可同时看到两面）。

`beat_flash` 对所有音频模式生效，不只是 `spectrum`。

无论 PipeWire 以多大的块交付数据，分析都按精确的 20 ms 分块进行；音频层
接管灯带时，叠加层以 50 Hz（分析速率）重新合成，而不是平时的 30 Hz——
30 Hz 去采样 50 Hz 的数据，正是"灯条在跳步"的观感来源。

### 让灯带"有节奏感"

如果看起来只有亮度在闪，说明分析是对的，但设置不适合当前的音乐。关键有
三点：

1. **别猜，看数字。** 在同一台机器、同一首歌下运行探针：

   ```sh
   python3 tools/led_audio_probe.py --demo          # 内置鼓点测试音
   python3 tools/led_audio_probe.py                 # 实际 sink 的声音
   python3 tools/led_audio_probe.py --leds 17 --mode spectrum
   ```

   它会逐 20 ms 打印电平条、16 个频段电平、以及将要发送的灯带效果，并标出
   每次 `BEAT`。如果 `BEAT` 从不出现，说明该音量下音乐里没有低频起始；如果
   电平一直顶满，说明 dB 窗口太窄。桌面管理器窗口底部也有同样的灯带挂件
   （见 [桌面配置管理器](#桌面配置管理器)），只想看颜色时用它就够了。

2. **想要节奏感就用 `spectrum`。** 电平条只改变*长度*，观感就是亮度变化；
   `audio_mode = spectrum` 每个频段一条，底鼓点亮左端、镲片点亮右端。

3. **然后按这个顺序调：**

   | 现象 | 调整 |
   | --- | --- |
   | 灯条几乎总是满格、变化很小 | 把 `audio_level_floor` 提到 −30（或降低 `audio_level_ceiling`） |
   | 灯条抖动而不是脉动 | 降低 `spectrum_attack`（0.5）、提高 `spectrum_release`（0.4） |
   | 安静段落完全没反应 | `spectrum_agc = vivid`；反之想要更真实用 `off` |
   | 闪光抓不住底鼓 | 提高 `beat_sensitivity`（1.6–2.0），保持 `beat_flash = true`；压缩得很厉害的混音、低频很挤的混音需要这一步 |
   | 每个镲片都闪 | 降低 `beat_sensitivity`（1.1–1.2） |
   | 闪光在两端看不见 | 已修：音频层平时压在 78% 基线，拍点推回 100% 并轻微发白；若仍嫌弱，把 `beat_flash` 关掉再打开观察差异 |
   | 灯带低端从不动 | 提高 `spectrum_gain`（1.2–1.5） |
   | 低音炮模式想更快"松手" | 降低 `audio_bass_adapt`（3–4 秒） |
   | 低音炮模式余晖太长 | 降低 `audio_bass_release`（0.1–0.15 秒） |
   | 低音炮不够敏感 | 降低 `audio_bass_threshold`（0.2–0.25） |
   | 有灯随机亮起，但实时灯带正常 | 该灯珠不在我们发出的帧里：`num_leds` 要等于真实灯珠数（程序不会向设备查询，帧长度就是 `num_leds`） |

   节拍检测只认**低频的上升**（默认低于约 120 Hz 的时域能量），不看绝对电平，
   因此压住持续贝斯线的底鼓也能闪；反过来，持续低音、镲片和噪声都不会触发。

这项没有用户配置项：桥接程序会**自动识别**桌面会话所有者——依据
`/run/user/<uid>` 下的 PipeWire/PulseAudio 套接字，多个候选时用 logind
的活动图形会话消歧——并在每 5 秒的重试中重新识别，因此稍后登录或切换
用户都无需重启服务。sink 会先用 `wpctl` 解析成节点 id，`wpctl` 不可用时
回退到 `@DEFAULT_AUDIO_SINK@`。

由于捕获的是默认 sink 的监听信号，走其他输出的声音（例如默认输出是耳机
而游戏走 HDMI）不会被采集到。音乐停止后，灯带会回到 Steam 的最新帧；若
Steam 从未输出过帧，则熄灭。

两者默认关闭，因为激活期间会遮住 Steam 自身效果。所有设置位于
`/etc/steamos-wled.conf`，也可以在桌面管理器中修改——其中的
“音频”标签页提供下面的显示模式、频谱配色、自动增益与节拍调节，其“高级”面板
收纳不常改的参数；温度相关项在“温度”标签页。

## 一键安装

### 启动安装器

在 SteamOS 3.x、Bazzite（或其他 rpm-ostree Fedora 系统）、Nobara、
CachyOS 上以 root 运行安装器：

无参数交互安装的命令和提示流程见[快速上手](#快速上手)。也可以通过命令行
选项提供配置：

```sh
sudo ./install.sh --wled 192.168.1.50 --num-leds 8
```

### 发行版准备

安装器会检测发行版，并在询问配置前准备内核构建环境：

- **SteamOS：** 临时解除根文件系统只读状态，安装 `base-devel`、匹配的
  `linux-neptune-*-headers`、Tkinter 和 polkit，退出时恢复原状态。
  SteamOS 本身就能通过 Steam 的识别，因此不需要兼容启动器。
- **Bazzite / rpm-ostree：** 通过 `rpm-ostree` 分层安装缺少的构建和 GUI
  依赖。若系统事务正在运行或需要重启，按提示处理后重新运行安装器。
- **CachyOS / Arch：** 查找当前内核所属软件包并安装匹配头文件、
  `base-devel`、Tkinter 和 polkit；若内核由 Clang 构建，则准备 Clang/LLVM。
- **Nobara / Fedora：** 优先安装匹配的 `kernel-devel-uname-r`，不可用时
  使用默认 `kernel-devel`，并安装构建和 GUI 依赖。

### 验证范围

- **安装流程：** 已在 Bazzite、CachyOS 和 Nobara 上测试通过。
- **Steam 灯效界面至真实 WLED：** 已在 Bazzite 完成端到端验证。
- **其他内核、Secure Boot、串口控制器和硬件组合：** 需在目标系统验证；
  CI 未覆盖所有组合。

### 物理 LED 数量

`--num-leds` 表示物理灯带的灯珠数量。Steam 始终看到 17 个逻辑 Valve LED；
桥接程序会把这 17 个源灯珠映射到配置的物理数量。

**请把它设成灯带的真实长度。** 这是桥接程序唯一知道的长度，它发出的每一帧都
正好是这个长度：帧里没有提到的灯珠会保留设备上原有的颜色，看起来就像"本该
熄灭的灯自己亮了"（`audio_direction = center` 时还会破坏对称）。程序不会向
设备查询任何信息，因此帧永远不会短于 `num_leds`。

### 内核更新与 Secure Boot

内核模块始终在 `/opt/steamos-wled/kernel` 中构建并通过 `insmod` 加载，
不会写入 `/lib/modules`。这使其可以安装在不可变系统上。内核升级后，
若 `.ko` 与运行内核不匹配且对应头文件已安装，桥接服务会在启动时自动
重新构建模块。如果缺少匹配的头文件，服务日志会说明缺少什么；安装头文件
后重启 `steamos-wled.service` 或重新运行安装器。

启用 Secure Boot 时，模块必须由固件信任的密钥签名。若存在 Fedora
`akmods` 密钥（Nobara 和部分 Bazzite 配置），安装器会尝试使用它；否则
请使用已注册的密钥签名，或关闭 Secure Boot。

### 无人值守安装

无人值守或脚本安装时，使用 `--no-prompt` 并通过参数提供所有必需设置，例如：

```sh
sudo ./install.sh --no-prompt \
  --output-mode usb \
  --usb-device /dev/ttyACM0 \
  --usb-protocol adalight \
  --usb-baud 115200 \
  --num-leds 64
```

使用 `--no-prompt` 时，命令行未指定的值会从现有的
`/etc/steamos-wled.conf` 读取；只有全新安装且缺少必需值才会失败。如需完全
非交互地自动发现控制器，加上 `--discover-wled`；安装器会扫描本地网段，
没有设备响应时给出明确错误：

```sh
sudo ./install.sh --no-prompt --discover-wled --num-leds 64
```

命令行选项主要面向脚本安装和测试；日常使用推荐交互方式，现有配置会自动
填入每一个提示。

### Steam 兼容启动器与自启动

兼容启动器需要原生 Steam（`/usr/bin/steam`）；Flatpak 版 Steam 受沙箱限制，
无法访问本项目的灯带设备。通过兼容启动器启动 Steam 后，Steam 会把当前环境
识别为 Steam Machine 使用的 SteamOS，从而启用自带的灯光设置。这个处理只
对 Steam 生效，系统实际的 `/etc/os-release` 文件不会被修改。

安装器会立即启用并启动 LED 桥接服务。在 Bazzite、Nobara 和 CachyOS 上，
安装器会创建 `/usr/local/bin/steam-steamos-wled` 和
`/usr/local/bin/steam` 符号链接，使桌面模式以及通过 `PATH` 解析
`CLIENTCMD="steam ..."` 的游戏模式会话都通过兼容启动器启动 Steam。
若原先存在 `/usr/local/bin/steam`，安装器会备份它，卸载时恢复。

如果系统 Steam 快捷方式直接运行 `/usr/bin/steam`，安装器也会为检测到的
桌面用户在 `~/.local/share/applications` 创建快捷方式覆盖项，使其改用
兼容启动器；不会修改系统软件包的快捷方式文件，卸载时会恢复或移除此覆盖项。

安装器默认会询问是否在桌面登录时自动启动 Steam（全新安装默认启用）；可用
`--no-steam-autostart` 禁用，或用 `--steam-autostart` 无提示启用。
重装时该提示的默认值取自现有自启动文件的实际状态，因此之前关掉的不会被
重新打开。自动启动会打开 Steam 主窗口，而不是静默启动到托盘。原生 Steam
不存在时会跳过兼容启动器。SteamOS 跳过桌面启动器和自动启动设置。

### 桌面配置工具

从桌面应用程序菜单打开 **SteamOS WLED Settings**，或在终端运行
`steamos-wled-manager`。管理器分为四个标签页：

- **输出**：输出方式、WLED 地址/端口（**自动检测**会执行与安装器相同的
  “已有地址 → mDNS → 本地扫描”流程）、物理 LED 数量、USB 设备/波特率/协议。
- **事件灯效**：叠加策略（`preempt`、`blend`、`idle_only`、`off`）、
  混合比例（只有 `blend` 策略下可编辑，其余灰显）、通知与
  成就持续时间、启动/关机/休眠/唤醒四个动画，以及预览通知和成就的按钮。
- **温度**：温度指示开关、偏热/过热阈值、指示灯珠数，以及通常只在配置文件里的
  温度死区与降温后延时释放。温度指示是持续状态，CPU 降温后要等这段延时才交回灯带。
- **音频**：顶部是**总开关**（`音频灯效`），同一行还并排放着**屏蔽 Steam
  灯效**和**屏蔽下载进度灯效**两个开关，右侧是**显示模式**下拉框；其下再分
  两个面板。**常规**两列排布：流水方向 / 静音后保持、频谱配色 / 自动增益、
  频段平滑与峰值点的两组数值、节拍闪亮 / 灵敏度，最后一排是**三个颜色**
  （低位色 / 高位色 / 主色）。点色块或「选色…」会打开管理器**自绘**的选色
  对话框——RGB 数字框、HSV 滑杆、预览与十二个常用颜色，标签与窗口语言一致
  ——取色即生效，其余改动也会在停止输入后自动下发；**高级**放不常改的参数：
  音频叠加触发电平、电平（dBFS）窗口、噪声抑制、频谱灵敏度/响应曲线、三个低音
  门控参数，面板顶部会写明当前显示模式。灰显规则与常规面板一致。

| 输出 | 事件灯效 | 温度 | 音频 · 常规 | 音频 · 高级 |
| --- | --- | --- | --- | --- |
| ![输出页：WLED 地址、端口、灯珠数量与 USB 串口设置](docs/images/manager-output-zh.png) | ![事件灯效页：叠加策略、混合比例灰显、各事件时长与测试按钮](docs/images/manager-events-zh.png) | ![温度页：指示开关、偏热/过热阈值、灯珠数、死区与降温后延时释放](docs/images/manager-temperature-zh.png) | ![音频页常规子面板：总开关连同两个屏蔽开关、显示模式在下拉框里，其下两列排布方向、保持、配色、增益、平滑、峰值点、节拍与三个颜色](docs/images/manager-audio-normal-zh.png) | ![音频页高级子面板：触发电平、电平窗口、噪声抑制、低音参数，按当前显示模式变灰](docs/images/manager-audio-advanced-zh.png) |

音频类选项**改动即生效**，无需保存：管理器在 250 ms 防抖后，通过桥接程序的
事件套接字发送一行 `config …`，因此可以边放音乐边试配色、试节拍灵敏度。
只有点击 **Save and Apply** 才会写入 `/etc/steamos-wled.conf`；服务未运行时
界面会直接提示，而不是静默失败。**当前显示模式用不到的项会自动变灰**，避免
调了个没作用的参数：

窗口底部有一条**实时灯带**，直接镜像灯条上的画面：管理器每秒 14 次通过事件
套接字查询 `preview`，取回的是帧循环最后真正发出去的那一帧，所以它显示的是灯
带上的像素，而不是第二套渲染器的猜测（Steam 画面、事件、温度、音频都包含在
内）。取消勾选 **实时灯带** 即停止轮询；服务没运行时该控件保持全黑。控件
右侧还显示分析到的**输入电平（dBFS）**，这是发现"系统混音器把采集流调小了"
最快的方法。

| 显示模式 | 流水方向 | 配色 / 自动增益 / 频段平滑 | 峰值点保持/回落 | 节拍闪亮 | 低位/高位色 | 主色 |
| --- | --- | --- | --- | --- | --- | --- |
| 渐变 | 有效 | 无效 | 有效 | 有效 | 有效 | 无效 |
| 单色 | 有效 | 无效 | 有效 | 有效 | 无效 | 有效 |
| 呼吸 | 无效（整条一起） | 无效 | 无效 | 有效 | 无效 | 有效 |
| 频谱 | 有效 | 有效 | 无效 | 有效 | 仅"按频率渐变"配色 | 无效 |
| 低音炮 | 有效——灯条从一端铺开 | 无效 | 无效 | 无效——门控本身就是脉冲 | 无效 | 有效 |

**节拍灵敏度跟随「节拍闪亮」开关**：关闭闪亮时它变灰，因为此时没有东西读它。
「静音后保持」对所有模式有效（它决定何时把灯带交还 Steam）。终端里也可以这样调：

```sh
python3 tools/led_event.py config audio_mode=spectrum beat_sensitivity=1.6
python3 tools/led_event.py config audio_palette=hue spectrum_agc=vivid
```

运行时只接受音频相关键，每个键都会校验（非法值保留原设置），改动只存在于
内存中。

点击 **Save and Apply** 会验证设置、写入 `/etc/steamos-wled.conf` 并重启桥接服务；
窗口也会显示当前服务状态。

管理器默认根据桌面语言选择中文或英文；语言选择器可以切换并保存当前桌面用户
的语言偏好。窗口在两种语言下都是**固定尺寸 724 × 664 像素**——切换语言不会
改变窗口大小，也不会让表单在鼠标下重排，下拉框按两种语言里最宽的标签实测宽度
——所以切换时控件不会跳动。在已安装兼容启动器的非 SteamOS 系统上，还可以
切换 Steam 桌面
登录时的自动启动。SteamOS 不使用此兼容启动器或该自启动选项。启用自启动时，
会打开普通 Steam 主窗口，而不是静默启动到托盘。

**Uninstall（卸载）** 按钮会先请求确认，再调用与 `sudo ./uninstall.sh` 相同的
特权卸载器。管理操作由内置 helper 通过 `pkexec` 执行。SteamOS 保存配置时会
临时解除根文件系统只读状态，并在完成后恢复原状态。
存在安装清单时，管理器会按清单恢复；没有清单的旧版安装默认保留
`/etc/steamos-wled.conf`。图形界面不提供命令行的 `--remove-config` 选项。

### 输出模式与串口参数

使用 `--output-mode usb` 或 `--output-mode both` 可启用 USB 串口输出。
所有选项见 `sudo ./install.sh --help`。
支持的波特率为 115200、230400、460800、500000、576000、921600、
1000000 和 1500000；控制器固件也必须支持所选速率。

当使用 `--output-mode both` 时，每路输出使用独立线程；一路阻塞或发生错误
不会阻止另一路工作，也不会让服务退出。USB 设备会按需打开，并每 5 秒重试；
重新插入后可自动恢复。可在日志中查找
`USB serial device ... unavailable`。WLED 使用 UDP DNRGB，不会确认远端
设备是否收到数据；本地发送错误会被记录，但不会阻塞 USB。每个 worker 只保留
最新的待发送帧。

### 卸载

```sh
sudo ./uninstall.sh
```

卸载器会停止桥接服务和冲突的旧服务，卸载虚拟 LED 模块，并依据安装前清单
恢复或删除项目文件。它还会恢复此前记录的旧服务启用/运行状态以及被替换的
`/usr/local/bin/steam`。在 SteamOS 上，它会临时关闭 `steamos-readonly`，
完成后恢复原状态。新版本安装会依据清单恢复安装前的配置和项目文件；
没有清单的旧版本默认保留 `/etc/steamos-wled.conf`，可传入
`--remove-config` 删除。

卸载不会自动移除系统构建工具、Python/Tkinter、polkit 或内核头文件。

## 验证安装

### 自动兼容性检查

[兼容性工作流](.github/workflows/compatibility.yml)覆盖：

- Python 与 Shell 测试，包括安装器输入和内核构建目录布局。
- SteamOS、Bazzite、Nobara、CachyOS 的发行版检测；SteamOS/CachyOS
  的头文件选择也会通过模拟 `pacman` 检查。
- Ubuntu、Fedora 和 Arch CI 环境中的管理器依赖。

CI 由 GitHub runner 执行，与开发者本机的操作系统无关。它不会加载内核
模块，也无法复现所有运行内核、Secure Boot、systemd 或 Steam 会话；
这些情况需要在目标系统验证。

### 真机验收

1. 安装后检查服务和逻辑 LED 接口：

   ```sh
   systemctl --no-pager status steamos-wled.service
   cat /sys/module/steamos_wled/parameters/num_leds
   ls /sys/class/leds/valve-leds0
   journalctl -u steamos-wled.service -b
   ```

2. 确认模块暴露 17 个逻辑 LED；物理输出数量可以不同。在非 SteamOS
   发行版上通过兼容启动器打开 Steam，测试纯色、呼吸、彩虹、巡逻和关闭。

3. 使用 USB 或双路输出时，拔出再接回串口适配器，确认 USB 能恢复且不影响
   WLED。

4. 若要确认 Steam 是否在发送帧，先停止桥接服务，再打开只能由单个进程读取
   的诊断设备：

   ```sh
   sudo systemctl stop steamos-wled.service
   python3 tools/led_watch.py --duration 30
   sudo systemctl start steamos-wled.service
   ```

5. 确认事件叠加层能接管并交回控制权：

   ```sh
   python3 tools/led_event.py status      # 空闲时应输出 "steam"
   python3 tools/led_event.py achievement # 金色闪烁，然后恢复 Steam
   python3 tools/led_event.py suspend     # 淡出
   python3 tools/led_event.py resume      # 扫入
   python3 tools/led_event.py status
   ```

   若闪烁没有出现，检查 `journalctl -u steamos-wled -b` 中是否有
   `Event socket listening on ...`；没有的话说明套接字路径不可写，或已被
   其他进程占用。

6. 启用 Secure Boot 时，确认模块由已注册的密钥签名。内核升级后再次检查，
   确认服务能用匹配头文件重建模块。

## 手动构建内核模块

标准的外部 kbuild 模块构建方式：

```sh
cd kernel
make                                    # 针对当前运行内核构建 .build/steamos_wled.ko
sudo modprobe led-class-multicolor      # 依赖模块，系统不一定自动加载
sudo insmod .build/steamos_wled.ko num_leds=17
```

Kbuild 产物统一放在 `kernel/.build/`，不会与源文件混在一起。
运行 `make clean` 可清除此构建目录。

`led-class-multicolor` 提供本模块需要的
`led_mc_calc_color_components` 和
`devm_led_classdev_multicolor_register_ext`。若依赖尚未加载，
`insmod` 会报 `Unknown symbol`；可在 `dmesg` 查看详情。

也可以使用 Makefile 提供的快捷目标，它会自动加载依赖：

```sh
make load NUM_LEDS=17     # 构建并 insmod
make reload               # rmmod、重新构建并 insmod
make unload
```

### 默认权限

`/dev/steamos_wled` 和 LED classdev 的 sysfs 属性（`effect`、
`multi_intensity`、`brightness` 等）默认归 root 所有。这适合通过 sudo
手动测试，但会阻止普通用户运行的程序（包括 Steam 客户端和
`steamos_wled_bridge.py`）访问设备。

模块会将 misc 设备节点设为 `0444`（只读即可，因为
`sw_dev_fops` 不实现 `write`）。classdev sysfs 属性有些由本模块创建，
有些由 `led-class-multicolor` 核心创建，因此通过 udev 规则统一处理：

```sh
cd kernel
make udev-install
```

此设置只需执行一次，会在重启和模块重新加载后继续生效。

### SteamOS 特有注意事项

`KDIR` 必须指向与当前运行内核**完全匹配**的头文件：Valve 使用
`neptune` 分支，通用 Arch `linux-headers` 并不匹配。Valve 以版本化软件包
发布对应头文件（例如 `linux-neptune-61-headers`、
`linux-neptune-72-headers`），`install.sh` 会检测当前内核并选择对应软件包。

还需注意：

- 安装头文件或重建模块时必须解除根文件系统只读状态。安装器会自动处理，
  并在退出时恢复原状态。
- SteamOS 系统更新会替换根文件系统。系统更新后请重新运行
  `sudo ./install.sh`，使头文件和 `/opt/steamos-wled` 与新内核匹配。

模块在 `/opt/steamos-wled/kernel` 中构建，并由 `steamos-wled.service`
通过 `insmod` 加载，因此不会修改 `/usr/lib` 下的文件。加载器位于
`/usr/local/bin/steamos-wled-load-module`；若内核已更新且匹配的头文件
已安装，它会在服务启动时重新构建模块。这解决了 SteamOS 每次内核更新
都需要重建模块的问题，无需引入 DKMS。

桥接服务以 root 运行，因为 `ExecStartPre` 需要 root 权限来加载模块。
Steam 本身仍以桌面用户运行，并通过 udev 修改权限后的 sysfs 属性访问 LED。
当前 udev 规则使用 `0666`，以保证安装后立即兼容 Steam；这也意味着本机所有
用户都能写 LED 控制属性。收紧权限需要管理用户组或 ACL，并处理桌面会话/重新
登录，因此本项目暂时保留该较宽的访问权限。

## 运行桥接程序

```sh
python3 bridge/steamos_wled_bridge.py --wled 192.168.1.50
```

除 Python 3 标准库外不需要额外依赖。使用 `--debug` 输出详细日志；
使用 `--device` 可指定非默认设备路径，`--port` 可指定 WLED UDP 端口。
`--overlay-mode` 可临时覆盖配置中的叠加策略，`--no-overlays` 会关闭全部
事件和状态叠加层，是判断“异常颜色来自桥接还是 Steam”的最快方法。
按 Ctrl+C 可正常退出，
退出前会关闭灯带。

### 单元测试

```sh
cd bridge && python3 -m unittest -v
```

Bridge 测试覆盖帧解析与合并、颜色映射、灯效渲染器帧计算、帧统计、输出
fanout 隔离，以及 USB 串口编码/重连（包括伪终端测试）。叠加层仲裁同样在
测试范围内：事件过期、事件与状态层的优先级、滞回与释放时序、四种策略模式、
事件套接字命令解析、通知分类、传感器解析，以及帧循环与叠加管理器之间的
衔接（`test_overlays.py`、`test_events.py`、`test_system_state.py`）。
这些测试不会加载内核模块，也不会在真实硬件上运行完整的阻塞式桥接服务。

在仓库根目录运行管理器测试：

```sh
python3 -m unittest manager.test_admin_helper manager.test_i18n \
  manager.test_discovery manager.test_live_preview \
  manager.test_settings_parity
```

覆盖设置校验（含叠加层设置）、语言、自动启动、SteamOS 只读状态及配置回滚，
以及使用注入响应验证 WLED 发现与探测。Shell 测试为：

```sh
bash tests/test_installer_platform.sh
bash tests/test_installer_settings.sh
bash tests/test_kernel_build_layout.sh
```

其中设置测试会启动一个本地 `/json/info` 替身，用来验证安装器的探测逻辑。

### 尚无真实 LED 时的测试

模块加载后，可以手动控制 `manual` 模式，在连接 WLED 前检查整个链路：

```sh
echo manual | sudo tee /sys/class/leds/valve-leds\[0\]/effect
echo "255 0 0" | sudo tee /sys/class/leds/valve-leds\[0\]/multi_intensity
echo 255 | sudo tee /sys/class/leds/valve-leds\[0\]/brightness
```

若桥接服务运行并连接到真实 WLED 设备，LED 0 应显示为纯红色。
`effect` 在所有 LED class device 之间共享（与真实驱动相同），所以只需设置一次。

## 故障排查

桥接程序和内核模块是两层独立链路；一层看到了写入，不代表另一层也收到，
因此故障时应分别检查。

**桥接程序（Python 用户空间）：** 使用 `--debug` 开启详细日志：

```sh
python3 bridge/steamos_wled_bridge.py --debug --wled 192.168.1.50
```

默认 info 级别下，有帧到达时每秒只记录一条汇总，而不是每帧都记录：

```
218 frames/s effect=manual lit=7/17 - Steam is driving the strip
```

帧速率和灯条进度是接口中观察下载进度的方式。`lit` 表示显示有效亮度的
LED 数；如果帧速率保持数百帧/秒且亮灯数量逐渐增加，说明 Steam 正在绘制
进度条。动画速度期间以及从动画到静止的转换会以 info 记录；较慢的变化
只记入 debug，因此一次性设置灯效不会产生大量日志。开启 `--debug` 后，
还会输出每帧的完整头部和每颗 LED 的紧凑十六进制 RGB 值
（每颗 LED 为 `rrggbb`）。

Python 程序不会热更新。更新桥接程序代码后，需要真正重启正在运行的进程；
否则旧进程会继续执行旧代码，而且不会提示版本过期。

**原始帧流：** 若要确认 Steam 有没有写入数据，可绕过桥接程序直接读取设备。
misc 设备只允许一个读取者，因此先停止服务。`tools/led_watch.py` 是源码仓库
中的诊断工具，安装器不会把它安装到系统目录；请在克隆的项目目录中运行：

```sh
sudo systemctl stop steamos-wled
python3 tools/led_watch.py            # 可加 --raw 输出每帧，--duration 30 限制时长
sudo systemctl start steamos-wled
```

如果只安装了 `/opt/steamos-wled` 而没有保留源码仓库，就不能直接运行上面的
相对路径命令；需要重新克隆项目或从项目源码运行该工具。

它会输出帧速率、灯条状态，并在效果或参数改变时记录一行，便于区分
“Steam 没有写入”和“桥接程序没有转发”。

**叠加层：** 颜色异常或某个叠加层看似卡住时，先问桥接程序当前谁在控制灯带：

```sh
python3 tools/led_event.py status
# {"governing": "temperature", "mode": "preempt"}
```

`governing` 为 `steam` 表示没有叠加层。迟迟不释放通常是电平仍高于阈值：温度
有 3 °C 滞回，音频在静音后保留 0.8 秒，且两者还会额外保持
`temp_release`/`audio_release` 秒。`clear` 只取消事件层（关机/休眠有自己的
优先级），命令行加 `--no-overlays` 可在测试时关闭全部叠加。启动日志会为每个
启用的来源记录一行：`Event socket listening on ...`、
`Notification overlay: ...`、`Power events: ...`、`Audio overlay: ...`。

**内核模块：** `enabled`、`effect`、通用字节字段和逐灯
`brightness_set` 等写入路径都有 `dev_dbg()` 跟踪。跟踪默认关闭；
启用后可以确认写入是否到达驱动：

```sh
echo 'module steamos_wled +p' | sudo tee /sys/kernel/debug/dynamic_debug/control
sudo dmesg -wH
```

这能帮助判断问题出在哪里：Steam 有没有写入灯光数据，数据有没有到达驱动，
以及桥接程序或 WLED 是否正常。Steam 自带的灯光设置需要通过兼容启动器打开；
`-testled` 创建的测试灯条不会控制真实设备。

**配置文件编码：** `/etc/steamos-wled.conf` 以 UTF-8 读取；在 Windows 上保存
过的文件（UTF-16 或 GBK 等旧代码页）会被容错解码，不会让服务陷入重启循环。
无法解码的字节只影响注释，管理器下次保存时会写回 UTF-8。

### 服务不断重启时

先确认 systemd 实际运行的内容：

```sh
systemctl cat steamos-wled
journalctl -u steamos-wled -n 40 --no-pager
```

旧版安装器生成的 unit 可能会给 `--wled` 传入空占位符
（例如 `... --wled --port 21324 ...`），导致 argparse 报
`argument --wled: expected one argument` 并以退出码 2 退出，systemd 随后
不断重启。重新运行 `sudo ./install.sh` 以更新 unit，并优先将连接信息保存在
`/etc/steamos-wled.conf`，不要在 unit 中覆盖它。`--wled ""` 会回退到配置
文件；但完全缺少参数值时无法恢复。

## 技术记录

兼容启动器启动 Steam 时，会让它识别为 Steam Machine 使用的 SteamOS，
但不会修改系统实际的 `/etc/os-release` 文件。在 Bazzite 上已验证，
Steam 可以通过灯光设置逐颗控制 LED，并将效果输出到 WLED。目前推荐
ESP32 + WLED；OpenRGB 加主板 ARGB 也试过，但依赖特定主板和额外配置。
