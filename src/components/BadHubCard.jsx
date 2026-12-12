import React, { useCallback, useEffect, useState } from "react";
import * as hub from "../lib/rojoBridge";

const Dot = ({ on }) => (
  <span className={"inline-block w-2 h-2 rounded-full mr-2 " + (on ? "bg-green-500" : "bg-red-500")} />
);

export function BadHubCard() {
  const [h, setH] = useState(null);
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  const [out, setOut] = useState(null);

  const refresh = useCallback(async () => {
    try {
      setH(await hub.health());
      setErr("");
    } catch (e) {
      setH(null);
      setErr("Bridge " + hub.bridgeUrl + " unreachable: " + e.message + " (run Launch-CaptainRojo.bat)");
    }
  }, []);

  useEffect(() => {
    refresh();
    const id = setInterval(refresh, 15000);
    return () => clearInterval(id);
  }, [refresh]);

  const s = (h && h.hub) || {};
  const rows = [
    ["Bridge :8787", !!h],
    ["Ollama :11434", s.ollama && s.ollama.up],
    ["ComfyUI :8188", s.comfyui && s.comfyui.up],
    ["Hermes process", s.hermes && s.hermes.process_running],
    ["Hermes HTTP API", s.hermes && s.hermes.http_api_listening],
    ["LU Engine :11435", s.lu_engine && s.lu_engine.port_11435],
    ["Node JERRY", s.jerry && s.jerry.up],
  ];
  const go = async (fn) => {
    setBusy(true);
    try {
      setOut(await fn());
    } catch (e) {
      setOut({ error: e.message, body: e.body });
    } finally {
      setBusy(false);
    }
  };
  const btn = "px-3 py-2 rounded text-sm text-white disabled:opacity-50 ";

  return (
    <div className="bg-white rounded-lg shadow p-6 mb-6">
      <div className="flex justify-between items-center mb-3">
        <h2 className="text-lg font-semibold">B.A.D. Hub <span className="text-xs text-gray-500">{hub.bridgeUrl}</span></h2>
        <button className="text-sm text-red-600" onClick={refresh}>Refresh</button>
      </div>
      {err && <p className="text-sm text-red-600 mb-2">{err}</p>}
      <div className="grid grid-cols-2 gap-1 text-sm mb-4">
        {rows.map(([k, v]) => (
          <div key={k}><Dot on={v} />{k}</div>
        ))}
      </div>
      <div className="flex gap-2 flex-wrap">
        <button disabled={busy} className={btn + "bg-red-600"} onClick={() => go(() => hub.dispatch("node.telemetry", {}, { seat: "oracle" }))}>Dispatch: telemetry</button>
        <button disabled={busy} className={btn + "bg-gray-800"} onClick={() => go(() => hub.dispatch("repo.status", {}, { seat: "executor" }))}>Dispatch: repo status</button>
        <button disabled={busy} className={btn + "bg-purple-700"} onClick={() => go(() => hub.render("Amethyst crystal cluster, B.A.D. Studio promo, cinematic lighting", { wait: 120 }))}>Render (ComfyUI)</button>
      </div>
      {out && out.outputs && out.outputs.length > 0 && (
        <img className="mt-3 rounded max-h-64" src={hub.outputUrl(out.outputs[0])} alt="ComfyUI render" />
      )}
      {out && (
        <pre className="mt-3 text-xs bg-gray-900 text-green-200 p-3 rounded overflow-auto max-h-48">{JSON.stringify(out, null, 2)}</pre>
      )}
    </div>
  );
}
