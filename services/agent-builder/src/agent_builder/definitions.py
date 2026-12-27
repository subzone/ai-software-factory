"""Turn what a person filled in into the agent's files, and back."""

import re
import unicodedata
from typing import Any

import yaml
from jsonschema import Draft202012Validator

SECRET_NAME = "agent-secrets"
MAIL_KEYS = ("address", "username", "imapHost", "smtpHost", "authServer")
TRIGGER_KEYS = ("folder", "match", "includeAutomatic", "maxPerHour")
DEFAULT_TEST = {"ask": "Hello, can you help me?", "expect": "A polite reply that offers help."}


class FormProblem(Exception):
    """Something the person has to change in the form."""


class _Dumper(yaml.SafeDumper):
    pass


_Dumper.add_representer(str, lambda dumper, text: dumper.represent_scalar(
    "tag:yaml.org,2002:str", text, style="|" if "\n" in text else None))


def to_yaml(data: dict[str, Any]) -> str:
    return yaml.dump(data, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=110)


def slug(display_name: str) -> str:
    text = display_name.lower().translate(str.maketrans({"đ": "dj", "ß": "ss", "ø": "o", "ł": "l"}))
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")[:40].strip("-")
    text = re.sub(r"^[^a-z]+", "", text)
    if len(text) < 3:
        raise FormProblem("Give the agent a name with at least three letters from A to Z.")
    return text


def email_trigger(agent: dict[str, Any]) -> dict[str, Any] | None:
    return next((t for t in agent.get("triggers") or [] if t.get("type") == "email"), None)


def approval_required(tool: dict[str, Any], data_class: str) -> bool:
    """The platform's policy. CI checks it again; here it keeps people from choosing what CI refuses."""
    if tool["access"] != "read":
        return not (tool.get("unattended") and data_class == "public")
    return tool["internet"] and data_class != "public"


def _text(form: dict[str, Any], key: str) -> str:
    value = form.get(key)
    return value.replace("\r\n", "\n").strip() if isinstance(value, str) else ""


def build(form: dict[str, Any], owner: str, options: dict[str, Any], existing: dict[str, Any] | None) -> dict[str, Any]:
    """The agent definition for a filled-in form. `options` holds the platform's schema, tools and models."""
    for key, label in (("displayName", "a name"), ("description", "a short description"),
                       ("instructions", "instructions")):
        if not _text(form, key):
            raise FormProblem(f"The agent needs {label}.")
    data_class = form.get("dataClass", "internal")
    typed = form.get("mailbox") if isinstance(form.get("mailbox"), dict) else {}
    mailbox = {key: _text(typed, key) for key in MAIL_KEYS if _text(typed, key)}
    trigger: dict[str, Any] = {"type": "email", "mailbox": mailbox}
    match = {field: [str(v).strip() for v in values if str(v).strip()]
             for field, values in (form.get("match") or {}).items() if isinstance(values, list)}
    settings = {"folder": _text(form, "folder"), "match": {k: v for k, v in match.items() if v},
                "includeAutomatic": bool(form.get("includeAutomatic")), "maxPerHour": form.get("maxPerHour")}
    trigger.update({key: value for key, value in settings.items() if value})

    tools = []
    for chosen in form.get("tools") or []:
        tool = options["tools"].get(chosen.get("name")) if isinstance(chosen, dict) else None
        if not tool or not tool.get("label"):
            raise FormProblem("One of the chosen actions doesn't exist any more. Please reload the page.")
        tools.append({"name": chosen["name"],
                      "requireApproval": approval_required(tool, data_class) or chosen.get("requireApproval") is not False})
    automatic = [t["name"] for t in tools if not t["requireApproval"]]
    if "email_reply" in automatic and len(automatic) > 1:
        raise FormProblem("Replies can only go out by themselves if every other action waits for approval.")

    test = {"ask": _text(form, "testAsk"), "expect": _text(form, "testExpect")}
    agent = {
        **(existing or {"name": slug(_text(form, "displayName"))}),
        "displayName": _text(form, "displayName"),
        "description": _text(form, "description"),
        "owner": existing["owner"] if existing else owner,
        "dataClass": data_class,
        "instructions": _text(form, "instructions") + "\n",
        "triggers": [t for t in (existing or {}).get("triggers", []) if t["type"] != "email"] + [trigger],
        "tools": tools,
    }
    agent.setdefault("model", next(name for name, m in options["models"].items() if m["location"] == "local"))
    agent.setdefault("limits", {"maxTurns": 6, "monthlyBudgetUsd": 0})
    agent["tests"] = ([test] if all(test.values()) else (existing or {}).get("tests", [DEFAULT_TEST])[:1]) \
        + (existing or {}).get("tests", [])[1:]
    errors = sorted(Draft202012Validator(options["schema"]).iter_errors(agent), key=lambda e: list(e.path))
    if errors:
        error = max(errors[0].context, key=lambda e: len(e.path), default=errors[0])
        where = [str(p) for p in error.absolute_path if isinstance(p, str)]
        raise FormProblem(f"Please check {where[-1] if where else 'the form'}: {error.message}"[:300])
    return agent


def to_form(agent: dict[str, Any]) -> dict[str, Any]:
    trigger = email_trigger(agent) or {"mailbox": {}}
    test = (agent.get("tests") or [DEFAULT_TEST])[0]
    return {
        **{key: agent.get(key, "") for key in ("name", "displayName", "description", "instructions", "owner", "dataClass")},
        "mailbox": trigger["mailbox"],
        **{key: trigger[key] for key in TRIGGER_KEYS if key in trigger},
        "tools": agent.get("tools") or [],
        "testAsk": test["ask"], "testExpect": test["expect"],
    }
