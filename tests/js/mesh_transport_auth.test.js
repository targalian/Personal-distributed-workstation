/* B1g shared transport identity and credential regressions. */
const { test } = require("node:test");
const assert = require("node:assert/strict");
require("../../lan_mesh/web/static/mesh_transport.js");

function clientFor(data) {
  const values = new Map([["lan_mesh_token", "node-token"]]);
  const storage = {
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: key => values.delete(key),
  };
  const client = globalThis.MeshTransport.create({
    storage, fetch: async () => ({ ok: true, json: async () => data }),
  });
  return { client, values };
}

for (const [name, data, expected, required] of [
  ["strict auth off retains validated node token",
    {auth_enabled: false, auth_required: true, role: "boss", mesh_token: ""}, "node-token", true],
  ["anonymous identity clears stale token",
    {auth_enabled: false, auth_required: true, role: "", mesh_token: ""}, "", true],
  ["auto auth off retains node token",
    {auth_enabled: false, auth_required: false, role: "boss", mesh_token: ""}, "node-token", false],
  ["issued mesh token replaces stored token",
    {auth_enabled: true, auth_required: true, role: "boss", mesh_token: "mt"}, "mt", true],
  ["legacy response falls back to auth_enabled",
    {auth_enabled: true, role: "boss", mesh_token: "mt"}, "mt", true],
  ["mesh token stored independently of auth switch",
    {auth_enabled: false, auth_required: true, role: "boss", mesh_token: "mt"}, "mt", true],
]) {
  test(name, async () => {
    const { client, values } = clientFor(data);
    await client.ensure();
    assert.equal(client.getMeshToken(), expected);
    assert.equal(values.get("lan_mesh_token") ?? "", expected);
    assert.equal(client.getAuthState().authRequired, required);
    assert.equal(client.getAuthState().authEnabled, data.auth_enabled);
  });
}
