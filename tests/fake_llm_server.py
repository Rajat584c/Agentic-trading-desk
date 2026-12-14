"""Tiny OpenAI-compatible fake LLM used by tests/test_offline.py.

It answers like each agent would (markdown reports, PM JSON, tool calls) so the full crew
pipeline can be tested without Groq or Ollama. Not used in real runs.
"""
import json
import os
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG = []


def reply(body):
    msgs = body.get("messages", [])
    text = "\n".join(m.get("content") or "" for m in msgs if isinstance(m.get("content"), str))
    tools = [t["function"]["name"] for t in body.get("tools", [])]
    tool_msgs = [m for m in msgs if m.get("role") == "tool"]
    LOG.append({"tools": tools, "n_tool_msgs": len(tool_msgs), "head": text[:80]})

    def call(name, args):
        return {"role": "assistant", "content": None, "tool_calls": [{
            "id": f"call_{name}_{len(tool_msgs)}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}]}

    if "build_order_plan" in tools:
        if not tool_msgs:
            return call("build_order_plan", {"veto_symbols": [], "caution_symbols": [], "hold_symbols": []})
        pid = re.search(r'"plan_id":\s*"([^"]+)"', tool_msgs[-1].get("content", "")) 
        return {"role": "assistant", "content": f"plan_id: {pid.group(1) if pid else 'unknown'}\n\nNo vetoes. Plan built."}
    if "submit_orders" in tools:
        if len(tool_msgs) == 0:
            pid = re.search(r"plan_id: (\S+)", text)
            return call("submit_orders", {"plan_id": pid.group(1)} if pid else {})
        if len(tool_msgs) == 1:
            return call("ensure_stop_losses", {})
        return {"role": "assistant", "content": "Execution report: orders submitted, stops checked.\n\n" + tool_msgs[0]["content"][:300]}
    if "You are the team's memory" in text and "Return ONLY a JSON object" in text:
        return {"role": "assistant", "content": json.dumps({
            "lessons": ["fake lesson: protect winners"], "avoid_symbols": [], "caution_symbols": [],
            "hold_symbols": [], "message_to_risk_manager": "fake message"})}
    m = re.search(r"Decide for EVERY one of these symbols: ([A-Z, ]+)\.", text)
    if m and "Return ONLY a JSON object" in text:
        syms = [s.strip() for s in m.group(1).split(",") if s.strip()]
        acts = ["BUY", "BUY", "HOLD", "BUY"]
        dec = [{"symbol": s, "action": acts[i % 4], "conviction": 0.6, "reason": f"fake decision {i}"} for i, s in enumerate(syms)]
        return {"role": "assistant", "content": "```json\n" + json.dumps({"market_view": "fake view", "decisions": dec}) + "\n```"}
    if "Stance:" in text:
        return {"role": "assistant", "content": "Stance: NEUTRAL\n- fake regime bullet"}
    return {"role": "assistant", "content": "| Rank | Symbol |\n|---|---|\n| 1 | FAKE |\n\nfake analyst report"}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b'{"data":[]}')

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if os.getenv("FAKE_LLM_LOG"):
            with open(os.getenv("FAKE_LLM_LOG"), "a") as fh:
                fh.write(json.dumps({k: v for k, v in body.items() if k not in ("messages",)}) + "\n")
        msg = reply(body)
        out = {"id": "fake", "object": "chat.completion", "created": int(time.time()), "model": body.get("model"),
               "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls" if msg.get("tool_calls") else "stop"}],
               "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}}
        data = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
