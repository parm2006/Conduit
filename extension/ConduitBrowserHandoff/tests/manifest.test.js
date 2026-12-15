import test from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";

const PINNED_EXTENSION_ID = "gbfkiojnaidaamihoaikgddkcmfeafma";

test("shipping manifest has only the required MV3 permissions", async () => {
  const manifest = JSON.parse(await readFile(new URL("../manifest.json", import.meta.url)));

  assert.equal(manifest.manifest_version, 3);
  assert.equal(manifest.name, "ConduitBrowserHandoff");
  assert.deepEqual(manifest.permissions.sort(), ["nativeMessaging", "tabs"]);
  assert.equal(manifest.incognito, undefined);
  assert.equal(manifest.background.type, "module");
  assert.equal(manifest.content_scripts, undefined);
  assert.equal(manifest.host_permissions, undefined);
});

test("shipping manifest pins a deterministic extension key and ID", async () => {
  const manifest = JSON.parse(await readFile(new URL("../manifest.json", import.meta.url)));

  assert.equal(typeof manifest.key, "string");
  assert.ok(manifest.key.length > 0);
  const der = Buffer.from(manifest.key, "base64");
  assert.equal(der.toString("base64"), manifest.key);

  const digest = createHash("sha256").update(der).digest().subarray(0, 16);
  let extensionId = "";
  for (const byte of digest) {
    extensionId += String.fromCharCode(97 + (byte >> 4));
    extensionId += String.fromCharCode(97 + (byte & 0x0f));
  }
  assert.match(extensionId, /^[a-p]{32}$/);
  assert.equal(extensionId, PINNED_EXTENSION_ID);
});
