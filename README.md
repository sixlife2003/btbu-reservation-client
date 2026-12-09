# 北京工商大学图书馆预约系统 v2.1

Windows 桌面预约助手，支持官网平面图、编号选座和定时预约，同时提供兼容命令行入口。

## Windows 单文件版

在 [GitHub Release](https://github.com/sixlife2003/btbu-reservation-client/releases/tag/v2.1.0) 下载 `BTBU-Reservation-Client-v2.1.0-windows-x64.exe`，双击启动。适用于 64 位 Windows，无需安装 Python 或额外依赖。

从旧版升级时，在「账号与一键导入」点「导入旧版配置」，选择旧客户端目录里的 `reservation_config.json`。账号、收藏和设置会保存到 `%LOCALAPPDATA%\BTBUReservationClient`，凭据使用当前 Windows 账户的 DPAPI 加密，旧文件保留。下次更换 EXE 时，应用会继续使用该数据目录。

## 从源码启动

源码版需要 Python 3.9+（含 Tkinter）。依赖见 [requirements.txt](btbu_reservation_client/requirements.txt)。

在 `btbu_reservation_client` 目录中双击 [start_gui.bat](btbu_reservation_client/start_gui.bat) 打开桌面界面，或双击 [start_cli.bat](btbu_reservation_client/start_cli.bat) 打开命令行菜单。启动器优先使用 `py -3`，也支持 `python`。启动所需依赖缺失时，启动器会从 `requirements.txt` 安装。

也可以从仓库根目录打开 PowerShell，运行以下命令。

```powershell
Set-Location .\btbu_reservation_client
python -m pip install -r requirements.txt
python gui.py
# 命令行入口
python final.py
```

## 首次配置与 F12 一键导入

1. 在学校官方预约系统正常登录；需要验证码时在官方页面手动完成。
2. 按 F12 打开“网络 / Network”，找到自己的 `/ic-web/` 请求，复制为 cURL（bash 或 cmd）或 PowerShell。也支持复制原始 HTTP 请求头或 JSON 参数。
3. 打开“账号与一键导入”，选择或新增本机账号，把内容粘贴到导入区，点击“解析并填入当前账号”。复制内容仅在本机解析，不会执行命令；导入成功后粘贴区清空。
4. 点击“测试连接并自动识别学号”。内部学号 `appAccNo` 应使用服务器返回的 `accNo`，不要把登录账号直接当成内部学号。Token/Cookie 有效时，内部学号和默认座位可以暂时留空，连接测试会自动补全学号并保存。
5. 通过选座中心查询主选座位和备选队列，填写预约日期、开始和结束时间，再确认发送。

Token、Cookie 和内部学号显示在专用账号字段中；Token/Cookie 默认遮罩，可单独切换显示。日志、诊断和提示消息会脱敏。不要把抓包内容、配置或历史脚本发给他人，也不要上传公开仓库。

## 四个标签页

| 标签 | 功能 |
| --- | --- |
| 预约控制台 | 单人 / 双人模式、账号 A/B 的主选与备选座位、日期快捷键、时段预设、定时参数、实时倒计时、进度条、分色日志和尝试指标 |
| 选座中心与收藏夹 | 免登录刷新校区 → 楼层 → 阅览室余位；凭据有效时查询具体座位；图形选座、编号列表、搜索与空闲筛选；设置主选、追加备选、收藏和删除收藏 |
| 账号与一键导入 | 动态新增/删除账号（保留至少一个）、手工配置、抓包导入、连接测试与内部学号自动识别、DPAPI 存储开关 |
| 我的预约与诊断 | 查询日期范围内的预约及违约/信用记录；确认后取消或提前结束；保存服务地址、导出脱敏报告、打开日志目录 |

座位状态查询采用控制台当前日期和时间窗口，查询结果只表示当次服务器状态，不保证后续提交成功。对查询返回“未登录”的情况，请到账号页更新凭据。收藏保存在配置中，可一键填入控制台主选或加入备选队列。

查询阅览室后，点击「打开官网平面图」。客户端读取学校预约系统发布的阅览室底图与座位坐标，点选圆点可查看座位名称、编号和所选时段的状态，再设为主选、备选或收藏。绿色表示可预约，灰色表示占用或不可用，蓝色表示当前选中。官网缺少底图或座位坐标时可用卡片或编号列表选座。在「预约控制台」也可以直接手填编号。

## 主选、备选与双人协同

备选队列支持英文/中文逗号、分号或空格分隔的正整数，并按输入顺序去重。主选明确出现“座位已被预约 / 设备不可用”等座位冲突时，立即顺延下一备选；“已有预约、违约、黑名单”等账号限制会停止该账号任务。

双人模式选择两个不同账号，分别配置主选与备选，预约日期/时段/发送时刻共享。每个账号拥有独立 HTTP Session 和 Cookie 容器，结果分别记录；一个账号成功或认证失败不会自动停止另一个账号，停止按钮会共同停止两者后续请求。它不会使账号绕过学校的预约规则。

## 定时、限流与停止

定时流程先用多样本 `Date` 头校时，优先 `HEAD /`，不可用时回退公共 `GET /ic-web/seatMenu`。长时间等待会在发射前 25 秒再次校时，在前 8 秒预热连接；最终倒计时使用单调时钟，剩余不超过 0.5 秒时跳过阻塞预热。发射时刻为“目标发送时间 − 提前秒数”。校时失败会沿用本机时间或已有偏移，并记录原因。

HTTP Date 通常只有一秒分辨率，界面中的毫秒数是估计偏移/RTT，不能保证毫秒级绝对精度。网络超时、服务器开放时间、座位库存、账号资格仍决定最终结果。

| 模式 | 发送间隔 | 最多尝试 |
| --- | ---: | ---: |
| standard | 0.50 秒 | 20 |
| fast | 0.25 秒 | 30 |
| ultra | 0.20 秒 | 40 |

每个账号按单线程有界策略发送，默认任务持续 6 秒。POST 不在适配器层自动重放；成功、认证失效和终止性业务失败会停止。429 遵从 `Retry-After` 或指数退避；等待超过剩余任务时长则结束，连续限流也会停止。点击“停止任务”会取消等待和后续发送，已经发出的网络请求无法撤回。

## CLI 菜单

`final.py` 提供账号管理、连接体检与校时、选座与收藏、立即预约、定时预约、双人协同、预约/违约查询与取消/提前结束、脱敏诊断等八个入口。粘贴导入时以单独一行 `END` 结束，允许保留原始 HTTP 头与 JSON 之间的空行。Token/Cookie 手工输入使用隐藏输入。预约发送与修改已有预约都需要交互确认。

## 配置、安全与诊断

程序首次保存后生成本机 `reservation_config.json`。EXE 默认保存在 `%LOCALAPPDATA%\BTBUReservationClient`，源码版保存在 `btbu_reservation_client/`。示例 `reservation_config.example.json` 使用空凭据，不会直接用于连接。配置包括账号、收藏、备用座位、超时、校时样本数和预热/复校提前量。不要提交真实配置。

Windows 默认通过当前账户的 DPAPI 加密 Token/Cookie，旧明文配置在读取后下次保存时自动迁移；不会修改内存中的明文凭据。加密后的配置通常无法被其他 Windows 账户或其他计算机解密。关闭加密、非 Windows 或 DPAPI 不可用时会使用明文存储，顶部安全徽标会提示当前状态。DPAPI 不能保护已运行程序内存或网络传输。

学校服务地址默认 `http://libreservation.btbu.edu.cn`，HTTP 不保证传输机密性；只有学校提供并确认官方 HTTPS 地址后才应切换。不要在服务地址中嵌入账号密码。

日志位于当前数据目录的 `reservation_logs/`。诊断报告包含版本、掩码账号摘要、DPAPI 状态、最近脱敏日志，以及无凭据的 `HEAD /` 和 `GET /ic-web/seatMenu` 只读探测。导出诊断不会创建、取消或结束预约。旧版脚本与日志归档在开发工作区根目录的 `legacy_prototypes/`，其中有 SHA-256 清单。历史凭据应由用户在官方系统刷新。

本项目不求解或绕过滑块验证码，不绕过访问控制与限流，不支持用历史脚本中的凭据测试线上系统。请遵守学校规则，合理设置频率和时长。

## 构建与测试

在已安装 Windows x64 Python（含 Tkinter）的机器上，从仓库根目录运行 `powershell -NoProfile -ExecutionPolicy Bypass -File .\build_windows.ps1`。构建脚本使用独立环境，并在 `dist/` 生成单文件 EXE 与终端中的 SHA-256 校验值。

在 [btbu_reservation_client](btbu_reservation_client/) 中，`btbu_reserve/` 包含模型、配置、DPAPI、导入解析、协议分类、校时、HTTP 客户端、执行器和诊断模块。GUI 与 CLI 共用 `btbu_reserve/execution.py` 中的预约执行流程。`btbu_reserve/ui/` 包含主题、纯表单解析和四标签界面。`reservation_core.py` 和 `gui.py` 为兼容导出入口。

从仓库根目录运行以下命令，进入客户端目录后检查 Python 语法并运行离线测试。

```powershell
Set-Location .\btbu_reservation_client
python -c "import glob, py_compile; [py_compile.compile(p, doraise=True) for p in ['reservation_core.py','final.py','gui.py'] + glob.glob('btbu_reserve/*.py') + glob.glob('btbu_reserve/ui/*.py')]"
python -m unittest discover -s tests -v
```

测试使用生成的虚构凭据、模拟 HTTP 响应、临时配置/日志目录和 withdrawn Tk 窗口；不会向线上发送预约或修改请求。Windows 上会实际验证 DPAPI 加解密。需要安装带 Tk 的 Python；无图形显示服务的环境会明确跳过 Tk 实例测试，其余离线测试照常执行。
