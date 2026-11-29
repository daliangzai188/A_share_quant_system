# 2026-11-30 同步卡住：Mac 收不到虚拟机日志，改为自动恢复

## 现场（时间都是北京时间）

- 05:36~05:48：Mac 的 Wi-Fi 断了 4 次。VMware 日志 `vmware.log` 记 `primary if: (null)`，虚拟机网卡 `ethernet0` 跟着断开、重连。
- 05:37:09：Windows 上的 Syncthing 和 Mac 的连接超时断开（Mac 那边 05:38:06 记 `Lost primary connection`）。
  网络很快恢复：从虚拟机连 Mac 的 172.16.136.1:22000 是通的，但 Windows 上的 Syncthing 之后**再也没有去连 Mac**
  （平时是 Windows 主动连 Mac，Mac 这边一次连接请求都没收到）。
- 05:30:57 / 05:33:42：Mac 上最后一次收到通知转发程序日志 / QMT 日志副本。
- 06:05 左右：Mac 看门狗推送“🛑 虚拟机开着，但交易程序未确认运行”（转发程序日志 34 分钟没同步到 Mac）。
- 06:35:47：在虚拟机里用 Syncthing 自己的管理接口让它重启（`POST /rest/system/restart`），立刻连回 Mac，积压的日志同步过来。
- **交易没有受影响**：QMT 一直 `trading=run`、账户已验证、交易和行情连接都是绿色；05:30 以后没有任何报错、断连、门禁阻断；
  转发程序也一直正常（06:31 那行 `alive` 写着策略状态 6 秒前更新），只是它写的日志传不到 Mac。

## 改动（用户 11-30 要求：以后再遇到要自动处理，一分钟能处理就一分钟处理）

1. 新增 `qmt_native_phase0/qn_sync_watch.py`，通知转发程序（`qmt_notify_forwarder.py` 的 `watch_sync`）每 20 秒调用一次：
   - 问本机 Syncthing（127.0.0.1:8384，密钥从它自己的 `config.xml` 读，不打印、不写日志）有没有连着对方设备；
   - 连续断开满 1 分钟：Syncthing 在跑就让它重启；整个没在跑就用 `scripts/open_sync_status.py --start-only` 启动；
   - 两次处理至少隔 3 分钟；处理 3 次还连不上，推一次“⛔ 同步自动恢复失败”（报警级），之后每 10 分钟再试一次、不重复推送；
   - 处理过之后连回来，推一次“✅ 同步已自动恢复”（不响铃，夜里不吵人）；没处理就自己连回来的短暂断开不推送；
   - 查不清状态（没有密钥、接口报错）什么都不做。只碰同步程序：不碰 QMT、不碰交易、不改 Syncthing 设置和设备身份。
2. `scripts/mac_vm_watchdog.py`（Mac 看门狗，每 5 分钟）做备用：
   - 每次都查 Mac 上的 Syncthing 有没有连着虚拟机；连续 2 次没连上就重启 Mac 自己的 Syncthing（15 分钟内最多一次）；
   - 连续 3 次没连上就报警，不必等转发日志过期 30 分钟；
   - 报警分清两种情况：“⚠️ Mac和虚拟机的同步断开”（同步断了，不影响虚拟机里的交易，但 Mac 确认不了交易状态）和
     “🛑 虚拟机开着，但交易程序未确认运行”（同步连着，说明虚拟机那边的转发程序没在写日志）。

按这个做法，今天这种情况约 1~2 分钟自动恢复，不用人处理。

## 上线步骤

- 发布后，在虚拟机里重启通知转发程序：`powershell -ep bypass -f C:\A_System\qmt_native_phase0\restart_forwarder.ps1`；
  日志里出现 `notification forwarder started` 即可。之后同步正常时不会有任何新日志行（只有出事才写）。
- Mac 看门狗是复制到 `~/Library/Application Support/A_System/` 运行的，发布后要重新安装一次才生效：
  `/usr/bin/python3 scripts/install_mac_vm_watchdog.py --no-auto-start`（装完会等第一次检查并打印结果）。

## 没有自动处理的

- Windows 上的 Syncthing 进程在但接口不回应（卡死）：转发程序查不清状态，不动作；Mac 看门狗会在同步连续 3 次检查
  （约 10~15 分钟）没连上时报警。
- 虚拟机整个断网、Windows 停在登录界面、虚拟机关机：同步程序修不了，仍由 Mac 看门狗报警（虚拟机关机的情况工作日早上会尝试自动开机）。
