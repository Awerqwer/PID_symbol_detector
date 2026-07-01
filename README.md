# P&ID 火气设备和 I/O 点表统计工具

这个工具用于批量统计油气行业 P&ID / 工艺流程图中的火气设备，以及仪表 I/O 点表里的 `AI/AO/DI/DO` 点位。

## 重要说明

DWG 是专有二进制格式，Python 标准库不能可靠直接读取。程序的处理逻辑是：

1. 输入是 `.dxf`：直接解析。
2. 输入是 `.dwg`：调用本机已安装的 DWG 转 DXF 工具，再解析 DXF。

支持的外部转换器：

- ODA File Converter，命令名 `ODAFileConverter`
- LibreDWG，命令名 `dwg2dxf`
- 或设置环境变量 `DWG_TO_DXF` 指向自定义转换命令

如果没有转换器，请先在 CAD 软件中把 DWG 另存为 ASCII DXF，再运行本程序。

## 安装依赖

基础 CSV 输出不强制安装依赖。建议安装以下包以提升 DXF 兼容性并输出 Excel：

```bash
python3 -m pip install -r requirements.txt
```

## 使用方法

统计单个文件：

```bash
python3 pid_dwg_point_counter.py /path/to/PID-001.dxf
```

统计整个目录：

```bash
python3 pid_dwg_point_counter.py /path/to/drawings -o point_count_output
```

使用项目自定义规则：

```bash
python3 pid_dwg_point_counter.py /path/to/drawings -c config.example.json -o point_count_output
```

## 输出文件

程序会在输出目录生成：

- `summary.csv`：每张图的汇总数量，含火气设备、`AI/AO/DI/DO` 和 I/O 合计。
- `details.csv`：每个识别结果的明细，含位号、类型、图层、块名、坐标和证据文本。
- `point_count.xlsx`：如果安装了 `openpyxl`，会额外生成 Excel 汇总。
- `failures.csv`：有文件解析失败时生成，记录失败原因。

## 调整识别规则

不同项目的块名、图层名、设备位号规则差异很大。复制 `config.example.json` 后重点调整：

- `fire_gas_keywords`：火气设备相关块名、图层名、表格文字关键词。
- `fire_gas_tag_regex`：火气设备位号正则。
- `io_row_regex`：I/O 点表行识别正则，必须包含命名捕获组 `io_type` 和 `tag`。
- `io_signal_keywords`：用于从表格文字判断 `AI/AO/DI/DO` 的关键词。

## 建议工作流

先拿 2-3 张代表性图纸跑一遍，打开 `details.csv` 看误识别和漏识别，再微调 `config.example.json`。对于正式批量统计，建议以项目统一的图层名、块属性名、表格模板为准定制规则。
