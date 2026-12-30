"""Single-page UI for the public deletion challenge (no external assets)."""

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Forget Me — An Erasure Challenge by InfinityDB</title>
<style>
  :root { --bg:#0b0f14; --panel:#121821; --line:#223041; --text:#e8eef5;
          --muted:#93a4b8; --accent:#5eead4; --warn:#fbbf24; }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--text);
         font:16px/1.55 ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif; }
  main { max-width: 820px; margin: 0 auto; padding: 44px 20px 72px; }
  .tag { color:var(--accent); font-weight:600; letter-spacing:.08em;
         text-transform:uppercase; font-size:12px; }
  h1 { font-size: clamp(32px, 6vw, 52px); line-height:1.05; margin:12px 0 14px; }
  h1 span { color:var(--accent); }
  p.lead { color:var(--muted); font-size:18px; max-width: 650px; margin:0 0 26px; }
  .card { background:var(--panel); border:1px solid var(--line); border-radius:14px;
          padding:22px; margin:16px 0; }
  label { display:block; font-weight:600; margin-bottom:8px; }
  textarea { width:100%; min-height:96px; resize:vertical; background:#0b1118;
             color:var(--text); border:1px solid var(--line); border-radius:10px;
             padding:12px 14px; font:inherit; }
  textarea:focus { outline:2px solid var(--accent); border-color:transparent; }
  .row { display:flex; gap:12px; align-items:center; flex-wrap:wrap; margin-top:12px; }
  button { background:var(--accent); color:#07221d; border:0; border-radius:10px;
           padding:12px 20px; font-weight:700; font-size:16px; cursor:pointer; }
  button[disabled] { opacity:.55; cursor:wait; }
  .hint { color:var(--muted); font-size:13px; margin-top:8px; }
  pre { background:#080c11; border:1px solid var(--line); border-radius:10px;
        padding:12px; overflow:auto; font-size:13px; }
  .status { margin-top:16px; }
  .step { display:flex; gap:10px; align-items:flex-start; margin:8px 0; }
  .dot { width:10px; height:10px; border-radius:50%; margin-top:7px; flex:none;
         background:var(--line); }
  .step.ok .dot { background:var(--accent); }
  .step.bad .dot { background:var(--warn); }
  .muted { color:var(--muted); }
  a { color:var(--accent); }
  .download { display:inline-block; margin-top:12px; background:var(--accent);
              color:#07221d; font-weight:700; padding:11px 18px; border-radius:10px;
              text-decoration:none; }
  .note { border-left:3px solid var(--warn); padding:10px 14px; color:var(--muted);
          background:#17140c; border-radius:6px; margin-top:18px; font-size:14px; }
  ol, ul { padding-left:22px; }
  li { margin:6px 0; }
  code { background:#0b1118; border:1px solid var(--line); border-radius:5px;
         padding:1px 5px; font-size:13px; }
  .hidden { display:none; }
</style>
</head>
<body>
<main>
  <div class="tag">InfinityDB deletion challenge</div>
  <h1>Forget me.<br>Then <span>try to get it back.</span></h1>
  <p class="lead">Type a fact. InfinityDB stores it, erases it, and gives you an
    offline-verifiable receipt and the database files. Search the files for your
    fact yourself. If you find it, you win.</p>

  <div class="card">
    <label for="secret">A fact you can recognize later</label>
    <textarea id="secret" maxlength="200"
      placeholder="Example: My locker code is ZEBRA-4471-QUARTZ."></textarea>
    <div class="row">
      <button id="go">Forget it</button>
      <span class="hint">Max 200 characters. Do not enter a real password or card number.</span>
    </div>
    <div class="hint">A new, empty store is created for each try and wiped on the server
      before the answer returns.</div>
    <div id="status" class="status" aria-live="polite"></div>
  </div>

  <div id="result" class="card hidden">
    <h2 style="margin-top:0">What happened</h2>
    <div id="steps"></div>
    <div id="receiptBox" class="hidden">
      <p class="muted">Receipt digest</p>
      <pre id="digest"></pre>
      <a id="download" class="download" href="#" download="infinitydb-erasure-evidence.zip">
        Download the evidence zip</a>
      <p class="hint">The zip has the store, keyring, receipt, ledger and a verifier note.
        It is kept only in memory for 10 minutes and can be downloaded once.</p>
    </div>
  </div>

  <div class="card">
    <h2 style="margin-top:0">How to attack it</h2>
    <ol>
      <li>Download the zip and extract it.</li>
      <li>Search every byte for your fact:
        <pre>grep -ri "ZEBRA-4471-QUARTZ" .</pre></li>
      <li>Open the store with any SQLite tool. Look for atoms, keys or plaintext.</li>
      <li>Check the receipt with no network and no cryptography extra:
        <pre>python verify_receipt.py receipt.json</pre></li>
      <li>Try to restore an old copy. The store is sealed and its key was shredded.</li>
    </ol>
    <div class="note">Limit: this proves deletion from this store. It does not erase
      copies in model provider logs or copies kept outside this store. Both the
      sealed vault and the plaintext store keep a write-ahead deletion ledger;
      rolling back the ledger too is caught only by a published anchor.</div>
  </div>

  <p class="hint">Open source: <a href="https://github.com/infinitydb-ai/infinitydb">github.com/infinitydb-ai/infinitydb</a></p>
</main>
<script>
const $ = (id) => document.getElementById(id);
const secret = $("secret"), go = $("go"), statusEl = $("status");
const resultEl = $("result"), stepsEl = $("steps"), receiptBox = $("receiptBox");

function step(text, cls) {
  const row = document.createElement("div");
  row.className = "step " + (cls || "");
  const dot = document.createElement("span");
  dot.className = "dot";
  const label = document.createElement("span");
  label.textContent = text;
  row.appendChild(dot); row.appendChild(label);
  stepsEl.appendChild(row);
}

$("go").addEventListener("click", async () => {
  const text = secret.value.trim();
  if (text.length < 3) {
    statusEl.textContent = "Enter at least 3 characters.";
    return;
  }
  go.disabled = true;
  statusEl.textContent = "Storing, erasing and sealing the evidence…";
  resultEl.classList.add("hidden");
  stepsEl.replaceChildren();
  receiptBox.classList.add("hidden");
  try {
    const res = await fetch("/api/forget", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({secret: text})
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Request failed");
    secret.value = "";
    statusEl.textContent = "";
    resultEl.classList.remove("hidden");
    step("Stored the fact in a fresh sealed store.", "ok");
    step("Erased the entity and shredded its key.", "ok");
    step("Verified the receipt without a key: " +
         (data.verification.verified ? "valid" : "failed"),
         data.verification.verified ? "ok" : "bad");
    step("Atoms still readable after erase: " + data.receipt.atoms_readable +
         (data.receipt.atoms_readable === 0 ? " (none)" : " (FAIL)"),
         data.receipt.atoms_readable === 0 ? "ok" : "bad");
    step("Key present after erase: " + data.receipt.key_present_now,
         data.receipt.key_present_now === false ? "ok" : "bad");
    $("digest").textContent = data.receipt.digest;
    $("download").href = data.download;
    receiptBox.classList.remove("hidden");
  } catch (err) {
    statusEl.textContent = "Error: " + err.message;
  } finally {
    go.disabled = false;
  }
});
</script>
</body>
</html>
"""
