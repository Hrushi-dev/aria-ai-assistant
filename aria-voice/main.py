# -*- coding: utf-8 -*-
# ─── main.py ──────────────────────────────────────────────
# This is the only file you run for the VOICE assistant.
# It connects all modules together:
#
#   aria_ears.py  →  listens to your voice, returns text
#   assistant.py  →  routes to Ollama (LOCAL) or Gemini (CLOUD), gets reply
#   commands.py   →  executes PC actions
#   config.py     →  settings, model names, ALYA's prompt
#
# Switching modes — just say it out loud:
#   "switch to cloud" → Gemini API (fast, smart)
#   "switch to local" → Ollama qwen2.5:7b 

import os
import sys

sys.stdout.reconfigure(encoding='utf-8')

from rich.console import Console
from rich.panel import Panel

from assistant import ask_aria, build_conversation, update_memory, set_mode, get_mode
from commands import execute_command_with_feedback, _core_module, _clean_for_speech
from aria_ears import listen
from aria_voice import speak_streaming
from dynamic_island import DynamicIsland

console = Console()
island = DynamicIsland().start()
island.update("idle", "Waking up...")

# ─── SWITCH PHRASES ───────────────────────────────────────
_CLOUD_PHRASES = [
    "switch to cloud", "use cloud", "cloud mode",
    "use gemini", "switch to gemini", "enable cloud"
]
_LOCAL_PHRASES = [
    "switch to local", "use local", "local mode",
    "use ollama", "switch to ollama", "enable local", "go offline"
]


def _check_mode_switch(text: str) -> bool:
    """
    Checks if the user said a mode-switch phrase.
    If so, switches the mode and speaks confirmation.
    Returns True if a switch happened (so main loop skips LLM call).
    """
    lower = text.lower()

    if any(p in lower for p in _CLOUD_PHRASES):
        set_mode("CLOUD")
        msg = "Switching to Gemini Cloud. I'll be faster now."
        console.print(Panel(
            f"[bold magenta]Aria:[/bold magenta] {msg}",
            border_style="cyan", expand=False
        ))
        speak_streaming(msg)
        return True

    if any(p in lower for p in _LOCAL_PHRASES):
        set_mode("LOCAL")
        msg = "Switching to local mode. Fully offline now."
        console.print(Panel(
            f"[bold magenta]Aria:[/bold magenta] {msg}",
            border_style="yellow", expand=False
        ))
        speak_streaming(msg)
        return True

    return False


def _mode_badge() -> str:
    mode = get_mode()
    return "[bold cyan]☁ CLOUD[/bold cyan]" if mode == "CLOUD" else "[bold yellow]⚙ LOCAL[/bold yellow]"


# ─── CONVERSATION MEMORY ──────────────────────────────────
conversation = ""
pending_email = None

_CONFIRM_SEND_PHRASES = {"yes", "yeah", "yep", "sure", "send", "send it", "approve", "confirm", "go ahead", "do it", "yes send it", "okay send it"}
_CANCEL_EMAIL_PHRASES = {"no", "nope", "cancel", "stop", "abort", "reject", "don't send", "dont send", "never mind"}

# ─── START ────────────────────────────────────────────────
console.print(f"\n[bold cyan]--- System Initializing | Mode: {_mode_badge()} ---[/bold cyan]")
console.print("[dim]Say 'switch to cloud' or 'switch to local' to change engines.[/dim]\n")

with console.status("[bold magenta]Aria is waking up...[/bold magenta]", spinner="dots"):
    conversation = build_conversation(conversation, "*User just booted you up. Greet them briefly.*")
    _, _, startup_reply = ask_aria(conversation)
    conversation = update_memory(conversation, startup_reply)

# Print transcript first, THEN start TTS — both happen simultaneously
console.print(Panel(
    f"[bold magenta]Aria:[/bold magenta] {startup_reply}",
    border_style="magenta", expand=False
))
island.update("speaking", startup_reply)
speak_streaming(startup_reply)

# ─── MAIN LOOP ────────────────────────────────────────────
while True:
    # Show current mode in the listening prompt
    console.print(f"\n[dim]Mode: {_mode_badge()}[/dim]")
    island.update("listening", "Listening...")

    try:
        user_input = listen()
    except KeyboardInterrupt:
        island.update("thinking", "Shutting down...")
        with console.status("[bold magenta]Aria is thinking...[/bold magenta]", spinner="dots"):
            exit_prompt = build_conversation(conversation, "*User is leaving abruptly. Say a brief goodbye.*")
            _, _, exit_reply = ask_aria(exit_prompt)
        console.print(Panel(
            f"[bold magenta]Aria:[/bold magenta] {exit_reply}",
            border_style="magenta", expand=False
        ))
        island.update("speaking", exit_reply)
        speak_streaming(exit_reply)
        import time; time.sleep(4)   # let TTS finish before exit
        island.close()
        break

    # nothing heard — try again
    if not user_input:
        console.print("[dim cyan][system]: didn't catch that. try again.[/dim cyan]")
        island.update("idle", "Didn't catch that — listening again")
        continue

    console.print(Panel(
        f"[bold cyan]You:[/bold cyan] {user_input}",
        border_style="cyan", expand=False
    ))
    island.update("hearing", user_input)

    # exit commands
    if user_input.lower() in ["exit", "quit", "bye", "stop"]:
        with console.status("[bold magenta]Aria is thinking...[/bold magenta]", spinner="dots"):
            exit_prompt = build_conversation(conversation, f"{user_input}\n*User wants to leave. Say a brief goodbye.*")
            _, _, exit_reply = ask_aria(exit_prompt)
        console.print(Panel(
            f"[bold magenta]Aria:[/bold magenta] {exit_reply}",
            border_style="magenta", expand=False
        ))
        speak_streaming(exit_reply)
        import time; time.sleep(4)   # let TTS finish before exit
        break

    # ── Mode switch check (no LLM call needed) ──────────
    if _check_mode_switch(user_input):
        continue

    # ── Pending voice email confirmation ────────────────
    if pending_email is not None:
        norm = user_input.strip().lower().rstrip(".!?")
        pe = pending_email
        pending_email = None
        gw = _core_module("google_workspace")
        if norm in _CONFIRM_SEND_PHRASES:
            msg = gw.send_draft(pe["draft_id"]) if pe.get("draft_id") else gw.send_email(pe["to"], pe["subject"], pe["body"])
            reply = _clean_for_speech(msg) or f"Sent the email to {pe['to']}."
            console.print(Panel(f"[bold magenta]Aria:[/bold magenta] {reply}", border_style="green", expand=False))
            island.update("speaking", reply)
            speak_streaming(reply)
            continue
        elif norm in _CANCEL_EMAIL_PHRASES:
            if pe.get("draft_id"):
                gw.delete_draft(pe["draft_id"])
            reply = "Okay, cancelled that email draft."
            console.print(Panel(f"[bold magenta]Aria:[/bold magenta] {reply}", border_style="yellow", expand=False))
            island.update("speaking", reply)
            speak_streaming(reply)
            continue
        else:
            if pe.get("draft_id"):
                gw.delete_draft(pe["draft_id"])

    # append user message to history
    conversation = build_conversation(conversation, user_input)

    # send to active engine (LOCAL or CLOUD), get back action + reply
    engine_label = "Gemini" if get_mode() == "CLOUD" else "Ollama"
    island.update("thinking", f"{user_input}")
    with console.status(
        f"[bold magenta]Aria is thinking... ({engine_label})[/bold magenta]",
        spinner="dots"
    ):
        action, params, reply = ask_aria(conversation)

    # execute PC command if there is one
    if action != "none":
        console.print(f"[dim green][system]: Executing {action}...[/dim green]")
        island.update("thinking", f"Running {action}...")
    _, feedback, new_pending_email = execute_command_with_feedback(action, params)
    if new_pending_email:
        pending_email = new_pending_email
    if feedback:
        reply = feedback

    # save Aria's reply into memory
    conversation = update_memory(conversation, reply)

    # Print transcript FIRST — user sees it instantly.
    # speak_streaming() queues TTS in a background thread and returns
    # immediately, so transcript + voice start at the same time.
    console.print(Panel(
        f"[bold magenta]Aria:[/bold magenta] {reply}",
        border_style="magenta", expand=False
    ))
    island.update("speaking", reply)
    speak_streaming(reply)