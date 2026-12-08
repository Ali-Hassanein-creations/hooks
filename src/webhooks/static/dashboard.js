// Read-mostly view over the public API. Everything is rendered with textContent, never
// innerHTML, so URLs and ids from the API can't inject markup.
const $ = (id) => document.getElementById(id);
let key = sessionStorage.getItem("apiKey") || "";

async function api(path, method = "GET") {
  const r = await fetch(path, { method, headers: { Authorization: `Bearer ${key}` } });
  if (!r.ok) throw new Error(`${method} ${path}: ${r.status}`);
  return r.json();
}

function row(cells) {
  const tr = document.createElement("tr");
  for (const c of cells) {
    const td = document.createElement("td");
    if (c instanceof Node) td.append(c);
    else td.textContent = c ?? "";
    tr.append(td);
  }
  return tr;
}

function badge(text, cls) {
  const s = document.createElement("span");
  s.textContent = text;
  s.className = cls;
  return s;
}

const STATUS = { succeeded: "ok", dead_lettered: "bad", pending: "wait" };
const when = (t) => (t ? new Date(t).toLocaleString() : "");

async function refresh() {
  if (!key) return;
  try {
    const [eps, ds] = await Promise.all([
      api("/v1/endpoints?limit=100"),
      api("/v1/deliveries?limit=50"),
    ]);
    const urls = Object.fromEntries(eps.data.map((e) => [e.id, e.url]));
    $("endpoints").replaceChildren(
      ...eps.data.map((e) => {
        const open = e.circuit_open_until && new Date(e.circuit_open_until) > new Date();
        return row([
          e.url,
          badge(e.status, e.status === "enabled" ? "ok" : "wait"),
          open ? badge(`open until ${when(e.circuit_open_until)}`, "bad") : badge("closed", "ok"),
          String(e.consecutive_failures),
        ]);
      }),
    );
    $("deliveries").replaceChildren(
      ...ds.data.map((d) => {
        let action = "";
        if (d.status !== "pending") {
          action = document.createElement("button");
          action.textContent = "Replay";
          action.onclick = () => api(`/v1/deliveries/${d.id}/replay`, "POST").then(refresh, fail);
        }
        return row([
          when(d.created_at),
          urls[d.endpoint_id] ?? "(deleted endpoint)",
          d.event_id.slice(0, 8),
          badge(d.status, STATUS[d.status]),
          String(d.attempt_count),
          d.status === "pending" ? when(d.next_attempt_at) : "",
          action,
        ]);
      }),
    );
    $("error").textContent = "";
  } catch (e) {
    fail(e);
  }
}

function fail(e) {
  $("error").textContent = String(e.message || e);
}

$("login").onsubmit = (ev) => {
  ev.preventDefault();
  key = $("key").value.trim();
  sessionStorage.setItem("apiKey", key);
  $("key").value = "";
  refresh();
};
$("logout").onclick = () => {
  key = "";
  sessionStorage.removeItem("apiKey");
  $("endpoints").replaceChildren();
  $("deliveries").replaceChildren();
};

refresh();
setInterval(refresh, 5000);
