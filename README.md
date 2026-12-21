# libretv-sources

给 [LibreTV](https://github.com/LibreSpark/LibreTV) 用的**源清单体检 + 订阅发布**仓库。

它不存放任何影视内容，只做一件事：定期把 `sources.txt` 里的候选采集站跑一遍健康检查，把**能用的**整理成标准 JSON，供 LibreTV 直接订阅。

## 目录结构

```
libretv-sources/
├─ .github/workflows/update-sources.yml   定时/手动执行的流水线
├─ build_sources.py                       源检查与生成脚本
├─ sources.txt                            候选源清单（自己填）
├─ output/
│  ├─ sources.json                        LibreTV 原生订阅格式
│  ├─ tvbox.json                          TVBox 兼容格式
│  ├─ report.md                           体检报告
│  └─ stats.json                          汇总统计
└─ README.md
```

## 工作原理

1. `build_sources.py` 读取候选源（`sources.txt`，或仓库变量 `UPSTREAM_LISTS` 里配置的上游订阅）
2. 并发请求每个 Apple CMS 接口（`?ac=list`，空则回退 `ac=videolist`），校验返回 JSON、列表条数与耗时
3. 只有检查通过的源会写进 `output/sources.json`，失败的记录在 `report.md`
4. GitHub Actions 每 6 小时自动跑一次，也可手动触发，结果自动提交回仓库

## 在 LibreTV 里使用

登录 LibreTV → **设置 → 源管理 → 数据源订阅**，填入本仓库 `output/sources.json` 的 raw 地址：

```
https://raw.githubusercontent.com/<你的用户名>/libretv-sources/main/output/sources.json
```

保存后同步即可。TVBox 用户可用 `output/tvbox.json`。

## 自己加源

编辑 `sources.txt`，每行一个，两种写法都行：

```
我的源|https://example.com/api.php/provide/vod
https://another-example.com/api.php/provide/vod
```

推上去以后流水线会自动重跑（改动了 `sources.txt` 会触发）。

## 本地运行

```bash
python build_sources.py                    # 体检并生成 output/
python build_sources.py --check-play 3     # 额外抽检前 3 条播放地址
python build_sources.py --timeout 8 --concurrency 16
```

无第三方依赖，Python 3.8+ 即可。

## 仓库设置要点

- **Settings → Actions → General → Workflow permissions** 必须选 **Read and write permissions**，否则流水线无法把 `output/` 提交回仓库。
- 需要在 **Settings → Secrets and variables → Actions → Variables** 里配置 `UPSTREAM_LISTS` 时，值用英文逗号分隔多个订阅地址。

## 免责声明

本仓库仅提供**接口可达性检测与索引**能力，不存储、不缓存、不制作、不分发任何音视频文件，也不对第三方站点的内容合法性负责。
所有源均由使用者自行添加与维护，请遵守当地法律法规，仅用于个人学习与技术研究。
