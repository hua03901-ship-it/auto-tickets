import fs from "node:fs/promises";
import { FileBlob, SpreadsheetFile } from "@oai/artifact-tool";

const [, , inputPath, outputPath] = process.argv;
try {
  const workbook = await SpreadsheetFile.importXlsx(await FileBlob.load(inputPath));
  const image = await workbook.render({ sheetName: "核对完成", autoCrop: "all", scale: 1.5, format: "png" });
  await fs.writeFile(outputPath, new Uint8Array(await image.arrayBuffer()));
} catch (error) {
  console.error(error?.stack || error);
  process.exitCode = 1;
}
