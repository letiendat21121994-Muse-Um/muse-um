import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { test } from "node:test";

test("Windows portable launcher files keep CRLF line endings and UNC guard", () => {
  const bat = readFileSync("portable/windows/Mo Meta Video Ads.bat");
  assert.ok(bat.includes("\r\n"), "bat file must use CRLF");
  assert.equal(bat.toString("utf8").replace(/\r\n/g, "").includes("\n"), false, "bat file must not have bare LF");
  assert.ok(bat.toString("utf8").includes('"%ROOT:~0,2%"=="\\\\"'), "bat file must reject UNC network paths");

  const guide = readFileSync("portable/windows/HUONG DAN.txt");
  assert.equal(guide[0], 0xef);
  assert.equal(guide[1], 0xbb);
  assert.equal(guide[2], 0xbf);
  assert.ok(guide.includes("\r\n"), "HUONG DAN.txt must use CRLF");
});

test("package-windows.sh has valid bash syntax", () => {
  execFileSync("bash", ["-n", "scripts/package-windows.sh"]);
});
