import React, { useEffect, useState } from "react";
import * as crew from "../lib/crew";

export function CrewRosterCard() {
  const [members, setMembers] = useState([]);
  const [seat, setSeat] = useState("");
  const [prompt, setPrompt] = useState("Report status in one sentence.");
  const [busy, setBusy] = useState(false);
  const [out, setOut] = useState(null);
  const [err, setErr] = useState("");

  useEffect(() => {
    crew.roster()
      .then((r) => {
        const active = (r.crew || []).filter((m) => m.active);
        setMembers(active);
        if (active.length) setSeat(active[0].seat);
      })
      .catch((e) => setErr("Crew roster unavailable: " + e.message));
  }, []);

  const run = async (fn) => {
    setBusy(true);
    try { setOut(await fn()); } catch (e) { setOut({ error: e.message, body: e.body }); } finally { setBusy(false); }
  };

  return (
    <div className="bg-white rounded-lg shadow p-6 mb-6">
      <h2 className="text-lg font-semibold mb-3">B.A.D. Crew <span className="text-xs text-gray-500">{members.length} active seats</span></h2>
      {err && <p className="text-sm text-red-600 mb-2">{err}</p>}
      <div className="grid grid-cols-2 md:grid-cols-4 gap-2 mb-4">
        {members.map((m) => (
          <button key={m.seat} onClick={() => setSeat(m.seat)}
            className={"text-left rounded border p-2 text-sm " + (m.seat === seat ? "border-red-600 bg-red-50" : m.group === "egypt" ? "border-sky-400" : "border-gray-200")}>
            <div className="font-semibold">{m.emoji} {m.name}</div>
            <div className="text-xs text-gray-500">{m.rank}</div>
          </button>
        ))}
      </div>
      <select className="w-full border rounded p-2 mb-2 text-sm" value={seat} onChange={(e) => setSeat(e.target.value)}>
        {members.map((m) => <option key={m.seat} value={m.seat}>{m.emoji} {m.name} - {m.role}</option>)}
      </select>
      <textarea className="w-full border rounded p-2 mb-2 text-sm" rows={3} value={prompt} onChange={(e) => setPrompt(e.target.value)} />
      <div className="flex gap-2">
        <button disabled={busy || !seat} className="px-3 py-2 rounded text-sm text-white bg-red-600 disabled:opacity-50" onClick={() => run(() => crew.askSeat(seat, prompt))}>Dispatch to {seat || "..."}</button>
        <button disabled={busy || !seat} className="px-3 py-2 rounded text-sm text-white bg-gray-800 disabled:opacity-50" onClick={() => run(() => crew.pingSeat(seat))}>Ping</button>
      </div>
      {out && <pre className="mt-3 text-xs bg-gray-900 text-green-200 p-3 rounded overflow-auto max-h-48">{JSON.stringify(out, null, 2)}</pre>}
    </div>
  );
}
