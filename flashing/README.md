# OH2P 刷机方案（root + SSH + 自启动）

针对 Xiaomi 智能音箱 Pro（OH2P）固件 **1.62.2**。其他版本未测试，
补丁以 dry-run 结果为准自行评估。

> 风险自担：刷机失去保修，操作失误可能变砖（USB 救砖模式可恢复）。

## 原理

- system0/system1 分区是**纯 SquashFS 4.0 / XZ**，无签名校验——这是唯一可写入口
- boot 链（bootloader/tpl/boot0/boot1）为 AMLSECU 安全封装，**不可改也不需要改**
- 原厂已内置 Dropbear SSH 与 `S50dropbear` 开机调用，仅被 release 渠道门禁拦住
- 出厂 `/etc/dropbear/authorized_keys` 内置工厂调试公钥（`chen@beijing`），顺手替换关闭
- system1 保持原厂，U-Boot `boot_part` 一键切换双槽回滚

## 四个补丁

| 补丁 | 文件 | 作用 |
|---|---|---|
| `01-ssh.patch` | `/etc/init.d/dropbear` | 删除 release/ssh_en 启动门禁 |
| `02-rsa.patch.example` | `/etc/config/dropbear` + `/etc/dropbear/authorized_keys` | 关闭密码登录；**替换工厂公钥为你的公钥**（占位符需先填好） |
| `03-ota.patch` | `/bin/ota`、`/bin/flash.sh`、`/etc/init.d/wireless` | 掐断三条 OTA 升级路径，防补丁被云端打回 |
| `04-start.patch` | `/etc/rc.local` | 增加 `/data/init.sh` 自启动钩子 |

`02-login.patch` 是上游的密码登录替代方案（改 shadow + pam），本项目默认不用，
仅作参考。

## 流程

### 1. 备份原厂分区（必做，救砖的命根子）

断电重插后在 0.6 秒 USB 启动窗口内用 Amlogic 刷机工具 v6.0.0 只读导出
bootloader/tpl/boot0/boot1/system0/system1（共 102MB），**两次读取 SHA-256 一致**才作数。

### 2. 制作补丁固件

```bash
unsquashfs -d squashfs-root system0.bin
cd squashfs-root
# 生成自己的密钥对并填入 02-rsa.patch.example 的占位符
patch -p1 < ../patches/01-ssh.patch
patch -p1 < ../patches/02-rsa.patch      # 已填好你的公钥
patch -p1 < ../patches/03-ota.patch
patch -p1 < ../patches/04-start.patch

# 按原厂参数重打包（关键：压缩格式与块大小必须原样）
mksquashfs . ../root-patched.squashfs \
  -comp xz -b 131072 -noappend -all-root -always-use-fragments \
  -no-xattrs -no-exports -p "dev/console c 600 0 0 5 1"

# 大小必须 < 0x2800000 (40MiB，分区物理尺寸)
```

### 3. 刷写（写设备操作）

```bash
./update.exe identify                          # 抓 USB 启动窗口
./update.exe bulkcmd "setenv bootdelay 15"
./update.exe bulkcmd "setenv boot_part boot0"  # 指定从 boot0/system0 启动
./update.exe bulkcmd "saveenv"
./update.exe partition system0 root-patched.squashfs
```

刷完重新上电：`ssh root@<音箱IP>`（`~/.ssh/config` 需加
`HostKeyAlgorithms +ssh-rsa`——Dropbear 2017.75 较老）。

### 4. 回滚

任何不对劲，USB 窗口内：

```bash
./update.exe bulkcmd "setenv boot_part boot1"  # 切回原厂 system1
./update.exe bulkcmd "saveenv"
```

或用第 1 步的备份重刷 system0。

## 验证记录（2026-11-14 实测）

- 四补丁对 USB 导出的 system0（1.62.2, sha256 b1210c12…）全部干净应用
- 重打包镜像与原厂清单逐条一致（2117 项，含 dev/console）
- 刷写 30MB 传输 8 秒成功；重启后 ECDSA 免密登录
- 出厂 root 密码哈希为全机型固定值且被 libmico-pam 拦截，知道也登不进——
  必须走公钥补丁路线

## 致谢

- [stevenjoezhang/xiaoai-agent](https://github.com/stevenjoezhang/xiaoai-agent)
  的 deploy/client-patch（补丁与打包脚本来源）
- [idootop/open-xiaoai](https://github.com/idootop/open-xiaoai) 的刷机教程
  （v6.0.0 工具与命令序列）
