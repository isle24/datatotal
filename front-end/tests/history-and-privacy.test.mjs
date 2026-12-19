import assert from "node:assert/strict";
import test from "node:test";
import { historyCsv, historyRow, localHistoryCsv } from "../src/utils/history.js";
import { channelsPayload, settingsSaveError, validateChannels } from "../src/utils/settings-ux.js";

const bucket = { label: "09:00", timestamp: 172800, wan: { rxBytes: 50, txBytes: 330 }, lan: { rxBytes: 2, txBytes: 1 } };
test("CSV uses the displayed WAN and LAN order, raw byte counts and a UTF-8 BOM", () => {
  assert.deepEqual(historyRow(bucket), [50, 330, 2, 1]);
  const data = historyCsv([bucket]);
  assert.ok(data.startsWith("\uFEFF时间,首个采样时间戳(秒),公网下行(字节)"));
  assert.equal(data.split("\r\n")[1], "09:00,172800,50,330,2,1");
  for (const label of ["10-19", "2026-12"]) assert.ok(historyCsv([{...bucket, label}]).includes(label));
  assert.match(localHistoryCsv([{ timestamp: 172800, rx_bytes: 0, tx_bytes: 500 }]), /1970-01-03T00:00:00.000Z,0,500\r\n$/);
});
test("a remote server may not insert arbitrary spreadsheet formulas or columns", () => {
  for (const label of ["=1+1", "01-02,123", "@bad", "01-02\n1"]) assert.throws(() => historyCsv([{...bucket, label}]));
  assert.throws(() => historyCsv([{...bucket, wan: {rxBytes:"=1"}}]));
  assert.throws(() => localHistoryCsv([{timestamp:10, rx_bytes:-100, tx_bytes:1}]));
});
test("write-only settings preserve stored values until explicitly cleared", () => {
  const channel = { id: "c", type: "iyuu", name: "渠道", enabled: true, url: "", token: "", urlConfigured: true, urlHost: "example.test", tokenConfigured: true };
  assert.equal(validateChannels([channel]), "");
  assert.equal(validateChannels([{...channel, type: "webhook"}]), "");
  assert.match(validateChannels([{...channel, clearUrl: true, clearToken: true}]), /IYUU/);
  assert.match(validateChannels([{...channel, type: "webhook", clearUrl: true}]), /Webhook/);
  const send = channelsPayload([{...channel, url: "https://example.test", clearUrl: true}], "v2");
  assert.deepEqual(send, {channels: [{id: "c", type: "iyuu", name: "渠道", enabled: true, url: "", token: ""}], clearUrls: ["c"], clearTokens: [], expectedRevision: "v2"});
  assert.match(settingsSaveError({status:409}, "channels"), /通知渠道已变化/);
  assert.deepEqual(channelsPayload([{id:"c",url:"",token:""}]), {channels:[{id:"c",url:"",token:""}]});
});
