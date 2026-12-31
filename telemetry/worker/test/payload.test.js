import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { describe, it } from "node:test";

import {
  DETAIL_COLUMNS,
  DETAIL_MAPS,
  FAMILY_VALUES,
  MAX_BODY_BYTES,
  MAX_MAP_KEYS,
  MAX_VALUES_PER_FACET,
  MIN_INSTALLS,
  PING_COLUMNS,
  PingError,
  REASON_VALUES,
  SERIES_DAYS,
  SERIES_WEEKS,
  detailsRow,
  extrasRow,
  failureSide,
  fillDays,
  fillWeeks,
  hashInstall,
  pingRow,
  rankFacet,
  rankToolErrors,
  rankToolReasons,
  reasonsRow,
  shapeActivation,
  shapeDetailSums,
  shapeFamilies,
  shapeRetention,
  shapeStats,
  shapeVersions,
  statsWindow,
  validatePing,
  weekStart,
} from "../src/payload.js";

const NOW = new Date("2026-10-17T12:00:00Z");
const INSTALL = "3f2b8c1e-9a4d-4e6f-8b2a-1c3d5e7f9a0b";

function ping(overrides = {}) {
  return {
    v: 1,
    install: INSTALL,
    day: "2026-10-17",
    plugin: "0.4.0",
    qgis: "4.2.1",
    os: "macos",
    locale: "en",
    provider: "remote",
    dialect: "openai",
    runs: 3,
    applies: 2,
    failures: { timeout: 1 },
    tools: { run_python: 1, inspect_project: 5 },
    skills: { style: 2 },
    ...overrides,
  };
}

function ping3(overrides = {}) {
  return ping({
    v: 3,
    configured: true,
    family: "deepseek",
    retries: 1,
    checks: 2,
    sessions: 1,
    outcomes: { failed: 1, answered: 2 },
    modes: { plan: 1 },
    steps: { s2_3: 3 },
    ...overrides,
  });
}

function ping4(overrides = {}) {
  return ping3({ v: 4, tools: { query_layer: 6, download_osm: 2 }, tool_errors: { query_layer: 3, download_osm: 1 }, ...overrides });
}

function without(field, body = ping()) {
  delete body[field];
  return body;
}

function rejects(body, fragment) {
  assert.throws(
    () => validatePing(body, NOW),
    (error) => error instanceof PingError && error.message.includes(fragment),
    `expected an error mentioning ${JSON.stringify(fragment)}`,
  );
}

describe("validatePing", () => {
  it("accepts the contract example and normalizes it", () => {
    const result = validatePing(ping({ install: INSTALL.toUpperCase() }), NOW);
    assert.equal(result.install, INSTALL);
    assert.deepEqual(Object.keys(result.tools), ["inspect_project", "run_python"]);
    assert.equal(result.runs, 3);
    assert.equal("v" in result, false);
  });

  it("lets an install that called nothing omit the counter maps", () => {
    const body = ping();
    delete body.tools;
    delete body.skills;
    delete body.failures;
    const result = validatePing(body, NOW);
    assert.deepEqual([result.tools, result.skills, result.failures], [{}, {}, {}]);
  });

  it("accepts every listed os, provider and dialect", () => {
    for (const os of ["macos", "windows", "linux", "other"]) validatePing(ping({ os }), NOW);
    for (const provider of ["local", "remote"]) validatePing(ping({ provider }), NOW);
    for (const dialect of ["openai", "anthropic"]) validatePing(ping({ dialect }), NOW);
  });

  it("accepts a day up to eight days back and one ahead of the server date", () => {
    for (const day of ["2026-10-09", "2026-10-18"]) validatePing(ping({ day }), NOW);
  });

  it("accepts the week-old day of a client west of UTC", () => {
    // 20:00 on 2026-10-16 at UTC-10: the pending 2026-10-09 is seven days old there.
    validatePing(ping({ day: "2026-10-09" }), new Date("2026-10-17T06:00:00Z"));
  });

  it("accepts the limits themselves", () => {
    validatePing(ping({ plugin: "1".repeat(32), locale: "a".repeat(16), runs: 100000, applies: 0 }), NOW);
    validatePing(ping({ tools: { [`a${"b".repeat(48)}`]: 0 } }), NOW);
    const full = Object.fromEntries(Array.from({ length: MAX_MAP_KEYS }, (_, i) => [`tool_${i}`, 1]));
    validatePing(ping({ tools: full }), NOW);
  });

  it("rejects a body that is not an object", () => {
    for (const body of [null, [], "ping", 1]) rejects(body, "JSON object");
  });

  it("rejects unknown and missing fields", () => {
    rejects(ping({ ip: "1.2.3.4" }), "unknown field");
    for (const field of ["v", "install", "day", "plugin", "qgis", "os", "locale", "provider", "dialect", "runs"]) {
      rejects(without(field), `missing field ${field}`);
    }
    rejects(without("applies"), "missing field applies");
  });

  it("rejects another contract version", () => {
    for (const v of [5, "1", "4", 0, null]) rejects(ping({ v }), "v must be one of 1, 2, 3, 4");
  });

  it("accepts a v3 ping and keeps its maps in allowlist order", () => {
    const result = validatePing(ping3(), NOW);
    assert.equal(result.version, 3);
    assert.equal(result.configured, true);
    assert.deepEqual(result.details, {
      family: "deepseek",
      retries: 1,
      checks: 2,
      sessions: 1,
      outcomes: { answered: 2, failed: 1 },
      modes: { plan: 1 },
      plans: {},
      session_requests: {},
      to_apply: {},
      steps: { s2_3: 3 },
      durations: {},
      tokens: {},
    });
    assert.equal(validatePing(ping({ v: 2, configured: true }), NOW).details, null);
  });

  it("accepts every family and every allowlisted key", () => {
    for (const family of FAMILY_VALUES) validatePing(ping3({ family }), NOW);
    const full = Object.fromEntries(
      Object.entries(DETAIL_MAPS).map(([name, keys]) => [name, Object.fromEntries(keys.map((key) => [key, 1]))]),
    );
    validatePing(ping3(full), NOW);
  });

  it("requires the v3 fields and refuses them in older versions", () => {
    for (const field of ["family", "retries", "checks", "sessions", "configured"]) {
      rejects(without(field, ping3()), `missing field ${field}`);
    }
    rejects(ping({ v: 2, configured: true, family: "openai" }), "unknown field");
    rejects(ping({ v: 2, configured: true, outcomes: { failed: 1 } }), "unknown field");
  });

  it("rejects an unknown family, bad counts and keys outside an allowlist", () => {
    for (const family of ["OpenAI", "claude", "", null]) rejects(ping3({ family }), "family must be one of");
    for (const sessions of [-1, 1.5, "1", 100001]) rejects(ping3({ sessions }), "sessions must be an integer");
    rejects(ping3({ outcomes: { crashed: 1 } }), "outcomes has an unknown key");
    rejects(ping3({ to_apply: { r12: 1 } }), "to_apply has an unknown key");
    rejects(ping3({ tokens: JSON.parse('{"__proto__": 1}') }), "tokens has an unknown key");
    rejects(ping3({ durations: { t0_10: -1 } }), "durations.t0_10 must be an integer");
    for (const modes of [[], null, "plan"]) rejects(ping3({ modes }), "modes must be an object");
  });

  it("accepts a v2 ping and carries its new fields", () => {
    const result = validatePing(ping({ v: 2, configured: true, tool_errors: { run_python: 1 } }), NOW);
    assert.equal(result.version, 2);
    assert.equal(result.configured, true);
    assert.deepEqual(result.tool_errors, { run_python: 1 });
    assert.deepEqual(validatePing(ping({ v: 2, configured: false }), NOW).tool_errors, {});
  });

  it("leaves the v2 fields out of a v1 ping", () => {
    const result = validatePing(ping(), NOW);
    assert.equal(result.version, 1);
    assert.equal(result.configured, null);
    assert.deepEqual(result.tool_errors, {});
    rejects(ping({ configured: true }), "unknown field");
    rejects(ping({ tool_errors: { run_python: 1 } }), "unknown field");
  });

  it("requires a true or false configured in v2 and checks the tool errors map", () => {
    rejects(ping({ v: 2 }), "missing field configured");
    for (const configured of [1, "true", null]) rejects(ping({ v: 2, configured }), "configured must be true or false");
    rejects(ping({ v: 2, configured: true, tool_errors: { "Run Python": 1 } }), "tool_errors has a malformed key");
    rejects(ping({ v: 2, configured: true, tool_errors: { run_python: -1 } }), "tool_errors.run_python");
    rejects(ping({ v: 2, configured: true, url: "http://localhost" }), "unknown field");
  });

  it("rejects more errors for a tool than calls of it", () => {
    const v2 = { v: 2, configured: true, tools: { run_python: 2 } };
    validatePing(ping({ ...v2, tool_errors: { run_python: 2 } }), NOW);
    rejects(ping({ ...v2, tool_errors: { run_python: 3 } }), "tool_errors.run_python is more than its calls");
    rejects(ping({ ...v2, tool_errors: { inspect_project: 1 } }), "tool_errors.inspect_project is more than its calls");
    validatePing(ping({ ...v2, tool_errors: { inspect_project: 0 } }), NOW);
  });

  it("takes the reasons of a v4 ping only, in the allowlist's order, and never more than the tool's errors", () => {
    const sent = { query_layer: { other: 1, field_not_found: 2 }, download_osm: { timeout: 1 } };
    const result = validatePing(ping4({ tool_reasons: sent }), NOW);
    assert.equal(result.version, 4);
    assert.deepEqual(Object.entries(result.tool_reasons), [
      ["download_osm", { timeout: 1 }],
      ["query_layer", { field_not_found: 2, other: 1 }],
    ]);
    assert.deepEqual(reasonsRow(result, "hash"), ["hash", "2026-10-17", JSON.stringify(result.tool_reasons)]);
    assert.deepEqual(validatePing(ping4(), NOW).tool_reasons, {});
    assert.equal(validatePing(ping3(), NOW).tool_reasons, null);
    rejects(ping3({ tool_reasons: {} }), "unknown field");
    rejects(ping4({ tool_reasons: [] }), "tool_reasons must be an object");
    rejects(ping4({ tool_reasons: { query_layer: 3 } }), "tool_reasons.query_layer must be an object");
    rejects(ping4({ tool_reasons: { query_layer: { "Layer 'Parcels' not found": 1 } } }), "has an unknown key");
    rejects(ping4({ tool_reasons: { query_layer: { timeout: -1 } } }), "tool_reasons.query_layer.timeout");
    rejects(ping4({ tool_reasons: { query_layer: { timeout: 2, other: 2 } } }), "tool_reasons.query_layer is more than its errors");
    rejects(ping4({ tool_reasons: { list_layers: { other: 1 } } }), "tool_reasons names a tool without errors");
    rejects(ping4({ tool_reasons: { constructor: { other: 1 } } }), "tool_reasons names a tool without errors");
    assert.throws(
      () => validatePing(ping4({ tool_reasons: { "C:\\Users\\me\\roads.gpkg": { other: 1 } } }), NOW),
      (error) => error instanceof PingError && !error.message.includes("roads"),
    );
  });

  it("accepts a day as the plugin sends it, every map present and most of them empty", () => {
    const empty = Object.fromEntries(Object.keys(DETAIL_MAPS).map((name) => [name, {}]));
    const body = ping4({ ...empty, failures: {}, skills: {}, tool_reasons: {} });
    const result = validatePing(body, NOW);
    assert.deepEqual(result.tool_reasons, {});
    assert.deepEqual(result.details.outcomes, {});
  });

  it("rejects an install that is not a UUID", () => {
    for (const install of ["install-1", INSTALL.replaceAll("-", ""), `${INSTALL}0`, 42]) {
      rejects(ping({ install }), "install");
    }
  });

  it("rejects days that are malformed, unreal or too far away", () => {
    for (const day of ["2026-10-7", "17.10.2026", 20261017]) rejects(ping({ day }), "YYYY-MM-DD");
    for (const day of ["2026-02-30", "2026-13-01", "2026-10-00"]) rejects(ping({ day }), "real date");
    for (const day of ["2026-10-08", "2026-10-19", "2026-10-24", "2025-10-17"]) rejects(ping({ day }), "too far");
  });

  it("rejects malformed version strings and locales", () => {
    for (const plugin of ["", "1".repeat(33), "0.4.0 beta", "0.4/0", 4]) rejects(ping({ plugin }), "plugin");
    for (const qgis of ["", "4.2.1;drop", null]) rejects(ping({ qgis }), "qgis");
    for (const locale of ["", "a".repeat(17), "en1", "ru.RU"]) rejects(ping({ locale }), "locale");
  });

  it("rejects values outside the listed sets", () => {
    rejects(ping({ os: "MacOS" }), "os must be one of");
    rejects(ping({ provider: "cloud" }), "provider must be one of");
    rejects(ping({ dialect: "gemini" }), "dialect must be one of");
  });

  it("rejects counts that are not small non-negative integers", () => {
    for (const runs of [-1, 1.5, 100001, "3", true, null]) rejects(ping({ runs }), "runs must be an integer");
    rejects(ping({ applies: -2 }), "applies must be an integer");
  });

  it("rejects malformed counter maps", () => {
    for (const tools of [[], null, "inspect"]) rejects(ping({ tools }), "tools must be an object");
    for (const key of ["Inspect", "1tool", "_tool", "tool-name", `a${"b".repeat(49)}`, "__proto__"]) {
      rejects(ping({ skills: JSON.parse(`{${JSON.stringify(key)}: 1}`) }), "skills has a malformed key");
    }
    rejects(ping({ failures: { timeout: -1 } }), "failures.timeout must be an integer");
    rejects(ping({ failures: { timeout: 0.5 } }), "failures.timeout must be an integer");
    const crowded = Object.fromEntries(Array.from({ length: MAX_MAP_KEYS + 1 }, (_, i) => [`tool_${i}`, 1]));
    rejects(ping({ tools: crowded }), `more than ${MAX_MAP_KEYS} keys`);
  });
});

describe("hashInstall", () => {
  it("is the lower-case hex SHA-256 of the install id", async () => {
    const hash = await hashInstall(INSTALL);
    assert.equal(hash, createHash("sha256").update(INSTALL).digest("hex"));
    assert.match(hash, /^[0-9a-f]{64}$/);
  });

  it("hashes an upper-case resend to the same row key", async () => {
    const upper = validatePing(ping({ install: INSTALL.toUpperCase() }), NOW);
    assert.equal(await hashInstall(upper.install), await hashInstall(INSTALL));
  });
});

describe("pingRow", () => {
  it("lines values up with the columns and never carries the raw id", async () => {
    const hash = await hashInstall(INSTALL);
    const row = pingRow(validatePing(ping(), NOW), hash);
    assert.equal(row.length, PING_COLUMNS.length);
    const byColumn = Object.fromEntries(PING_COLUMNS.map((column, i) => [column, row[i]]));
    assert.equal(byColumn.install_hash, hash);
    assert.equal(byColumn.day, "2026-10-17");
    assert.equal(byColumn.tools, '{"inspect_project":5,"run_python":1}');
    assert.equal(byColumn.failures, '{"timeout":1}');
    assert.equal(row.includes(INSTALL), false);
  });
});

describe("extrasRow", () => {
  it("stores the v2 flag as a number and the errors as JSON", async () => {
    const hash = await hashInstall(INSTALL);
    const body = ping({ v: 2, configured: true, tools: { a_tool: 2, b_tool: 1 }, tool_errors: { b_tool: 1, a_tool: 2 } });
    assert.deepEqual(extrasRow(validatePing(body, NOW), hash), [hash, "2026-10-17", 1, '{"a_tool":2,"b_tool":1}']);
  });
});

describe("detailsRow", () => {
  it("lines the v3 fields up with the columns, maps as JSON", async () => {
    const hash = await hashInstall(INSTALL);
    const row = detailsRow(validatePing(ping3(), NOW), hash);
    const byColumn = Object.fromEntries(DETAIL_COLUMNS.map((column, i) => [column, row[i]]));
    assert.equal(row.length, DETAIL_COLUMNS.length);
    assert.equal(byColumn.install_hash, hash);
    assert.equal(byColumn.family, "deepseek");
    assert.equal(byColumn.sessions, 1);
    assert.equal(byColumn.outcomes, '{"answered":2,"failed":1}');
    assert.equal(byColumn.tokens, "{}");
    assert.equal(row.includes(INSTALL), false);
  });
});

describe("MAX_BODY_BYTES", () => {
  it("fits a v3 ping with every map full", () => {
    const full = Object.fromEntries(
      Object.entries(DETAIL_MAPS).map(([name, keys]) => [name, Object.fromEntries(keys.map((key) => [key, 100000]))]),
    );
    assert.ok(new TextEncoder().encode(JSON.stringify(ping3(full))).length < MAX_BODY_BYTES);
    assert.equal(MAX_BODY_BYTES, 8192);
  });
});

describe("statsWindow", () => {
  it("ends today and spans thirty and ninety inclusive days and thirteen weeks", () => {
    assert.deepEqual(statsWindow(NOW), {
      today: "2026-10-17",
      recentSince: "2026-09-18",
      seriesSince: "2026-07-20",
      thisWeek: "2026-10-12",
      weeksSince: "2026-07-20",
    });
  });

  it("crosses a year boundary", () => {
    assert.deepEqual(statsWindow(new Date("2027-01-05T00:00:00Z")), {
      today: "2027-01-05",
      recentSince: "2026-12-07",
      seriesSince: "2026-10-08",
      thisWeek: "2027-01-04",
      weeksSince: "2026-10-12",
    });
  });
});

describe("weekStart", () => {
  it("is the Monday of the ISO week", () => {
    assert.equal(weekStart("2026-10-12"), "2026-10-12");
    assert.equal(weekStart("2026-10-18"), "2026-10-12");
    assert.equal(weekStart("2027-01-01"), "2026-12-28");
  });
});

describe("fillWeeks", () => {
  it("returns every week of the window, zero where nobody was active", () => {
    const weeks = fillWeeks([{ week: "2026-10-05", new_installs: 2, returning_installs: 3 }], statsWindow(NOW));
    assert.equal(weeks.length, SERIES_WEEKS);
    assert.deepEqual(weeks[0], { week: "2026-07-20", new: 0, returning: 0 });
    assert.deepEqual(weeks.at(-2), { week: "2026-10-05", new: 2, returning: 3 });
    assert.deepEqual(weeks.at(-1), { week: "2026-10-12", new: 0, returning: 0 });
  });
});

describe("shapeRetention", () => {
  it("lists each period with its installs and the ones kept", () => {
    assert.deepEqual(shapeRetention({ installs_7: 4, kept_7: 1, installs_30: 2, kept_30: null }), [
      { days: 7, installs: 4, kept: 1 },
      { days: 30, installs: 2, kept: 0 },
    ]);
  });
});

describe("rankToolErrors", () => {
  it("orders tools by errors, keeps their calls and drops the ones without errors", () => {
    const ranked = rankToolErrors([
      { tool: "inspect_project", calls: 50, errors: 0, installs: 0 },
      { tool: "run_python", calls: 10, errors: 2, installs: MIN_INSTALLS },
      { tool: "download_osm", calls: 4, errors: 3, installs: MIN_INSTALLS },
      { tool: "add_layer", calls: 9, errors: 2, installs: MIN_INSTALLS },
    ]);
    assert.deepEqual(Object.entries(ranked), [
      ["download_osm", { errors: 3, calls: 4 }],
      ["add_layer", { errors: 2, calls: 9 }],
      ["run_python", { errors: 2, calls: 10 }],
    ]);
  });

  it("caps the number of tools", () => {
    const rows = Array.from({ length: MAX_VALUES_PER_FACET + 5 }, (_, i) => ({
      tool: `t${i}`,
      calls: 99,
      errors: i + 1,
      installs: MIN_INSTALLS,
    }));
    assert.equal(Object.keys(rankToolErrors(rows)).length, MAX_VALUES_PER_FACET);
  });

  it("drops a tool whose errors fewer than five installs reported", () => {
    const rows = [
      { tool: "run_python", calls: 10, errors: 2, installs: MIN_INSTALLS - 1 },
      { tool: "add_layer", calls: 9, errors: 2 },
    ];
    assert.deepEqual(rankToolErrors(rows), {});
  });
});

describe("rankToolReasons", () => {
  it("groups the reasons under their tool, most failures first, in the allowlist's order", () => {
    const ranked = rankToolReasons([
      { tool: "query_layer", reason: "other", n: 1, installs: MIN_INSTALLS },
      { tool: "query_layer", reason: "field_not_found", n: 4, installs: MIN_INSTALLS },
      { tool: "download_osm", reason: "no_result", n: 9, installs: MIN_INSTALLS + 2 },
    ]);
    assert.deepEqual(Object.entries(ranked), [
      ["download_osm", { no_result: 9 }],
      ["query_layer", { field_not_found: 4, other: 1 }],
    ]);
  });

  it("drops a pair fewer than five installs reported, and a reason outside the list", () => {
    const ranked = rankToolReasons([
      { tool: "query_layer", reason: "timeout", n: 7, installs: MIN_INSTALLS - 1 },
      { tool: "query_layer", reason: "bad_expression", n: 2, installs: MIN_INSTALLS },
      { tool: "run_python", reason: "a stored oddity", n: 5, installs: MIN_INSTALLS },
    ]);
    assert.deepEqual(ranked, { query_layer: { bad_expression: 2 } });
    assert.ok(REASON_VALUES.includes("other"));
  });
});

describe("fillDays", () => {
  it("returns every day of the window, zero where nobody pinged", () => {
    const rows = [{ day: "2026-10-16", installs: 2, runs: 5, applies: 1, sessions: 3, failed: 1 }];
    const sides = [{ day: "2026-10-16", side: "user", n: 4 }];
    const days = fillDays(rows, statsWindow(NOW), sides);
    const empty = { installs: 0, runs: 0, applies: 0, sessions: 0, failed: 0, agent_failures: 0, user_failures: 0 };
    assert.equal(days.length, SERIES_DAYS);
    assert.deepEqual(days[0], { day: "2026-07-20", ...empty });
    assert.deepEqual(days.at(-2), { ...rows[0], agent_failures: 0, user_failures: 4 });
    assert.deepEqual(days.at(-1), { day: "2026-10-17", ...empty });
  });
});

describe("failureSide", () => {
  it("puts setup, account, network and service failures on the user's side", () => {
    const outside = ["setup", "auth", "quota", "not_found", "connection", "connection_refused", "timeout", "busy", "prompt_cut"];
    const statuses = ["http_401", "http_403_permission_denied", "http_404", "http_429", "http_500", "http_503_unavailable"];
    for (const kind of [...outside, ...statuses]) assert.equal(failureSide(kind), "user", kind);
  });

  it("leaves a refused request, a plugin error and an unknown kind to the agent", () => {
    const own = ["http_400", "http_400_invalid_argument", "http_422", "context", "keyerror_transport_88", "other"];
    for (const kind of own) assert.equal(failureSide(kind), "agent", kind);
  });
});

describe("rankFacet", () => {
  it("orders values by count, then by name, within one facet", () => {
    const rows = [
      { facet: "os", value: "linux", n: 2, installs: MIN_INSTALLS },
      { facet: "os", value: "macos", n: 5, installs: MIN_INSTALLS },
      { facet: "os", value: "windows", n: 2, installs: MIN_INSTALLS },
      { facet: "qgis", value: "4.2.1", n: 9, installs: MIN_INSTALLS },
    ];
    assert.deepEqual(Object.entries(rankFacet(rows, "os")), [
      ["macos", 5],
      ["linux", 2],
      ["windows", 2],
    ]);
  });

  it("caps the number of values", () => {
    const rows = Array.from({ length: MAX_VALUES_PER_FACET + 20 }, (_, i) => ({
      facet: "tools",
      value: `t${i}`,
      n: i,
      installs: MIN_INSTALLS,
    }));
    const ranked = rankFacet(rows, "tools");
    assert.equal(Object.keys(ranked).length, MAX_VALUES_PER_FACET);
    assert.equal(Object.values(ranked)[0], MAX_VALUES_PER_FACET + 19);
  });

  it("keeps a value named like a prototype key as data", () => {
    const ranked = rankFacet([{ facet: "locale", value: "__proto__", n: 1, installs: MIN_INSTALLS }], "locale");
    assert.equal(Object.hasOwn(ranked, "__proto__"), true);
    assert.equal(JSON.stringify(ranked), '{"__proto__":1}');
  });

  it("drops a value fewer than five installs reported, however large its count", () => {
    const rows = [
      { facet: "skills", value: "style", n: 6, installs: MIN_INSTALLS },
      { facet: "skills", value: "acme_parcels", n: 100000, installs: MIN_INSTALLS - 1 },
      { facet: "skills", value: "unknown_installs", n: 7 },
    ];
    assert.equal(MIN_INSTALLS, 5);
    assert.deepEqual(rankFacet(rows, "skills"), { style: 6 });
  });
});

describe("shapeDetailSums", () => {
  it("lists every allowlisted key in order, zero where nothing was reported", () => {
    const sums = shapeDetailSums([
      { map: "outcomes", key: "failed", n: 3 },
      { map: "outcomes", key: "answered", n: 5 },
      { map: "modes", key: "unlisted", n: 9 },
    ]);
    assert.deepEqual(Object.keys(sums), Object.keys(DETAIL_MAPS));
    assert.deepEqual(Object.entries(sums.outcomes), [
      ["answered", 5],
      ["failed", 3],
      ["stopped", 0],
      ["limit", 0],
    ]);
    assert.deepEqual(sums.modes, { plan: 0, auto: 0 });
  });
});

describe("shapeFamilies", () => {
  it("orders families by installs and drops the ones fewer than five installs reported", () => {
    const families = shapeFamilies([
      { family: "ollama", installs: MIN_INSTALLS, runs: 9, failed: 0 },
      { family: "openai", installs: MIN_INSTALLS + 2, runs: 20, failed: 4 },
      { family: "zhipu", installs: MIN_INSTALLS - 1, runs: 50, failed: 1 },
    ]);
    assert.deepEqual(Object.entries(families), [
      ["openai", { installs: 7, runs: 20, failed: 4 }],
      ["ollama", { installs: 5, runs: 9, failed: 0 }],
    ]);
  });
});

describe("shapeActivation", () => {
  it("lists every step with every bucket", () => {
    const activation = shapeActivation({ installs: 3, configured_d0: 2, configured_never: 1, ran_d2_7: 1 });
    assert.deepEqual(activation, {
      installs: 3,
      configured: { d0: 2, d1: 0, d2_7: 0, d8_plus: 0, never: 1 },
      ran: { d0: 0, d1: 0, d2_7: 1, d8_plus: 0, never: 0 },
      applied: { d0: 0, d1: 0, d2_7: 0, d8_plus: 0, never: 0 },
    });
  });
});

describe("shapeVersions", () => {
  const version = (name, installs) => ({ version: name, installs, ran: 3, requests: 40, applies: 2 });

  it("lists the widely reported versions with their failures and tools", () => {
    const versions = shapeVersions(
      [version("0.4.4", 9), version("0.4.7", MIN_INSTALLS), version("0.4.6", MIN_INSTALLS - 1)],
      [
        { version: "0.4.4", side: "agent", n: 7 },
        { version: "0.4.4", side: "user", n: 12 },
        { version: "0.4.6", side: "agent", n: 3 },
      ],
      [
        { version: "0.4.4", tool: "run_processing", calls: 20, errors: 10, installs: MIN_INSTALLS },
        { version: "0.4.4", tool: "download_osm", calls: 4, errors: 4, installs: MIN_INSTALLS - 1 },
        { version: "0.4.7", tool: "run_processing", calls: 30, errors: 0, installs: MIN_INSTALLS },
        { version: "0.4.7", tool: "list_layers", calls: 50, errors: 1, installs: 8 },
      ],
    );
    assert.deepEqual(Object.keys(versions), ["0.4.4", "0.4.7"]);
    assert.deepEqual(versions["0.4.4"], {
      installs: 9,
      ran: 3,
      requests: 40,
      applies: 2,
      agent_failures: 7,
      user_failures: 12,
      tool_calls: 24,
      tool_errors: 14,
      tools: { run_processing: { errors: 10, calls: 20 } },
    });
    assert.deepEqual(versions["0.4.7"].tools, {
      list_layers: { errors: 1, calls: 50 },
      run_processing: { errors: 0, calls: 30 },
    });
    assert.deepEqual([versions["0.4.7"].agent_failures, versions["0.4.7"].user_failures], [0, 0]);
  });
});

describe("shapeStats", () => {
  it("produces exactly the public keys", () => {
    const stats = shapeStats({
      generated: NOW.toISOString(),
      window: statsWindow(NOW),
      totals: { installs_total: 4, installs_30d: 2 },
      days: [],
      facets: [
        { facet: "tools", value: "inspect_project", n: 7, installs: MIN_INSTALLS },
        { facet: "failures", value: "timeout", n: 30, installs: MIN_INSTALLS + 1 },
        { facet: "failures", value: "http_401", n: 40, installs: MIN_INSTALLS - 1 },
        { facet: "failures", value: "http_400", n: 9, installs: MIN_INSTALLS },
        { facet: "family", value: "openai", n: MIN_INSTALLS, installs: MIN_INSTALLS },
      ],
      failureSides: [
        { side: "user", n: 70, installs: 9 },
        { side: "agent", n: 9, installs: MIN_INSTALLS },
      ],
    });
    assert.deepEqual(Object.keys(stats), [
      "generated",
      "installs_total",
      "installs_30d",
      "days",
      "funnel",
      "weeks",
      "retention",
      "tool_errors",
      "tool_error_reasons",
      "plugin",
      "qgis",
      "os",
      "locale",
      "provider",
      "dialect",
      "tools",
      "skills",
      "failures",
      "family",
      "activity",
      ...Object.keys(DETAIL_MAPS),
      "families",
      "failure_installs",
      "failure_sides",
      "activation",
      "versions",
    ]);
    assert.deepEqual(stats.versions, {});
    assert.deepEqual(stats.tools, { inspect_project: 7 });
    assert.deepEqual(stats.failures, { timeout: 30, http_400: 9 });
    assert.deepEqual(stats.failure_installs, { timeout: 6, http_400: 5 });
    // The side's total counts every kind; the kinds listed are only the widely reported ones.
    assert.deepEqual(stats.failure_sides, {
      agent: { failures: 9, installs: 5, kinds: { http_400: 9 } },
      user: { failures: 70, installs: 9, kinds: { timeout: 30 } },
    });
    assert.deepEqual(stats.family, { openai: 5 });
    assert.deepEqual(stats.activity, { installs: 0, requests: 0, retries: 0, checks: 0, sessions: 0, applies: 0 });
    assert.deepEqual(stats.plans, { shown: 0, cancelled: 0, undone: 0, auto: 0 });
    assert.deepEqual(stats.families, {});
    assert.equal(stats.activation.installs, 0);
    assert.deepEqual(stats.os, {});
    assert.deepEqual(stats.funnel, { active: 0, configured: 0, ran: 0, applied: 0 });
    assert.equal(stats.weeks.length, SERIES_WEEKS);
    assert.deepEqual(stats.tool_errors, {});
    assert.deepEqual(stats.tool_error_reasons, {});
  });
});
