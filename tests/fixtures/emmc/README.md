# eMMC test fixtures

`cm4_mmc_extcsd_read.txt` is real, unedited output of `mmc extcsd read /dev/mmcblk0`
(mmc-utils) on a Raspberry Pi Compute Module 4 with eMMC ("Extended CSD rev 1.8
(MMC 5.1)"), copied verbatim from the issue body of
https://github.com/raspberrypi/linux/issues/4619 (opened 2021-10-07). It contains no
serial number or other device identity beyond the register dump.

The sysfs strings the tests build (`life_time` = `"0x%02x 0x%02x\n"`, `pre_eol_info`
= `"0x%02x\n"`, `type` = `"MMC"`/`"SD"`) follow the Linux kernel's
`drivers/mmc/core/mmc.c` and `bus.c`, which expose the same EXT_CSD bytes
267-269 (`PRE_EOL_INFO`, `DEVICE_LIFE_TIME_EST_TYP_A/B`).
