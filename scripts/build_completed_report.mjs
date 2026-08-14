import fs from "node:fs/promises";
import { SpreadsheetFile, Workbook } from "@oai/artifact-tool";

const [, , inputPath, outputPath] = process.argv;
if (!inputPath || !outputPath) throw new Error("usage: build_completed_report.mjs input.json output.xlsx");

const payload = JSON.parse(await fs.readFile(inputPath, "utf8"));
const workbook = Workbook.create();
const sheet = workbook.worksheets.add("核对完成");
sheet.showGridLines = false;

sheet.getRange("A1:J1").merge();
sheet.getRange("A1").values = [[`${payload.person} - 核对完成记录`]];
sheet.getRange("A1:J1").format = {
  fill: "#12395B",
  font: { bold: true, color: "#FFFFFF", size: 16 },
  horizontalAlignment: "center",
  verticalAlignment: "center",
};
sheet.getRange("A1:J1").format.rowHeight = 30;
sheet.getRange("A3:B4").values = [
  ["人员", payload.person],
  ["核对时间", payload.completed_at],
];
sheet.getRange("A3:A4").format = { fill: "#E7F2F8", font: { bold: true, color: "#12395B" } };
sheet.getRange("B4").format.numberFormat = "yyyy-mm-dd hh:mm";

const headers = [["项目分类", "订单项目", "对应发票", "订单金额", "发票金额", "差价", "核对时间", "订单归档文件", "发票归档文件", "匹配说明"]];
sheet.getRange("A6:J6").values = headers;
sheet.getRange("A6:J6").format = {
  fill: "#246B9C",
  font: { bold: true, color: "#FFFFFF" },
  horizontalAlignment: "center",
  verticalAlignment: "center",
  wrapText: true,
};

const startRow = 7;
const rows = payload.rows || [];
if (rows.length) {
  const values = rows.map((row) => [
    row.category, row.orders, row.invoices, row.order_amount, row.invoice_amount,
    null, row.checked_at, row.order_files, row.invoice_files, row.reason,
  ]);
  sheet.getRange(`A${startRow}:J${startRow + rows.length - 1}`).values = values;
  const formulas = rows.map((_, index) => [`=E${startRow + index}-D${startRow + index}`]);
  sheet.getRange(`F${startRow}:F${startRow + rows.length - 1}`).formulas = formulas;
  sheet.getRange(`D${startRow}:F${startRow + rows.length - 1}`).format.numberFormat = "¥#,##0.00";
  sheet.getRange(`G${startRow}:G${startRow + rows.length - 1}`).format.numberFormat = "yyyy-mm-dd hh:mm";
  sheet.getRange(`A${startRow}:J${startRow + rows.length - 1}`).format.wrapText = true;
  sheet.getRange(`A${startRow}:J${startRow + rows.length - 1}`).format.verticalAlignment = "top";
  sheet.getRange(`F${startRow}:F${startRow + rows.length - 1}`).conditionalFormats.add("cellIs", {
    operator: "notEqual", formula: 0, format: { fill: "#FDEAEA", font: { color: "#B93A3A", bold: true } },
  });
  sheet.tables.add(`A6:J${startRow + rows.length - 1}`, true, "CompletedReviewTable");
} else {
  sheet.getRange("A7").values = [["没有可归档的已确认匹配组"]];
}

sheet.freezePanes.freezeRows(6);
const widths = [14, 30, 30, 13, 13, 13, 24, 42, 42, 24];
widths.forEach((width, index) => sheet.getRangeByIndexes(0, index, Math.max(rows.length + 6, 7), 1).format.columnWidth = width);
sheet.getRange(`D${startRow}:F${Math.max(startRow + rows.length - 1, startRow)}`).format.horizontalAlignment = "right";
sheet.getRange(`A1:J${Math.max(startRow + rows.length - 1, 7)}`).format.font.name = "Microsoft YaHei";

const output = await SpreadsheetFile.exportXlsx(workbook);
await output.save(outputPath);
