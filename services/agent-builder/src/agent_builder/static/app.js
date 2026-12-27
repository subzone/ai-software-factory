// What people type and what others wrote is only ever added as text, never as HTML.

const PROVIDERS = {
  gmail: {
    label: "Gmail or Google Workspace",
    hosts: { imapHost: "imap.gmail.com", smtpHost: "smtp.gmail.com", authServer: "mx.google.com" },
    help: "Google needs an app password, not your normal password. It requires 2-step verification.",
    link: "https://myaccount.google.com/apppasswords",
  },
  yahoo: {
    label: "Yahoo Mail",
    hosts: { imapHost: "imap.mail.yahoo.com", smtpHost: "smtp.mail.yahoo.com" },
    help: "Yahoo needs an app password. Create one in your account under Security.",
  },
  other: { label: "Another provider", hosts: {}, help: "Many providers need an app password. Look for IMAP in their help pages." },
  microsoft: { label: "Outlook or Microsoft 365 (not possible yet)", hosts: {}, unsupported: true },
};
const DOMAINS = {
  "gmail.com": "gmail", "googlemail.com": "gmail", "yahoo.com": "yahoo",
  "outlook.com": "microsoft", "hotmail.com": "microsoft", "live.com": "microsoft", "msn.com": "microsoft",
};
const NAME = { internal: "Private", public: "Public information only" };

const page = document.getElementById("page");
let token = "";
let options = null;

// Small helpers

function el(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attributes)) {
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key in node && key !== "list") node[key] = value;
    else node.setAttribute(key, value);
  }
  node.append(...children.flat().filter((child) => child !== null && child !== undefined && child !== false));
  return node;
}

const field = (label, input, help) => el("label", { className: "field" }, el("span", {}, label), help && el("small", {}, help), input);

function choice(type, label, help, attributes) {
  const input = el("input", { type, ...attributes });
  return [el("label", { className: "choice" }, input, el("span", {}, label), help && el("small", {}, help)), input];
}

function say(target, text, bad = false) {
  target.replaceChildren(el("div", { className: bad ? "message bad" : "message", role: bad ? "alert" : "status" }, text));
}

async function signIn() {
  const response = await fetch("/api/auth/refresh", { method: "POST" });
  const found = response.ok ? await response.json().catch(() => ({})) : {};
  token = found.token || "";
  return Boolean(token);
}

async function api(path, body, again = true) {
  const response = await fetch(`api${path}`, {
    method: body ? "POST" : "GET",
    headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
    body: body && JSON.stringify(body),
  });
  if (response.status === 401 && again && (await signIn())) return api(path, body, false);
  const answer = await response.json().catch(() => ({ error: "The builder doesn't answer. Please try again." }));
  if (!response.ok) throw Object.assign(new Error(answer.error), { status: response.status });
  return answer;
}

/** Run a button's action: no double clicks, and errors appear next to the button. */
function action(button, target, work) {
  button.addEventListener("click", async () => {
    button.disabled = true;
    target.replaceChildren();
    try {
      await work();
    } catch (error) {
      say(target, error.message, true);
    } finally {
      button.disabled = false;
    }
  });
  return button;
}

// Your agents

async function showList() {
  const { agents, changes } = await api("/agents");
  const { admin } = options.user;
  const card = (item, note, ...links) => el("section", { className: "card" },
    el("div", { className: "row" }, el("h2", {}, item.displayName), el("div", {}, ...links)),
    el("p", {}, item.description),
    el("p", { className: "quiet" }, [note, item.address, admin && item.owner].filter(Boolean).join(" · ")));
  const changing = new Set(changes.map((change) => change.name));
  page.replaceChildren(
    el("div", { className: "row" }, el("h1", {}, admin ? "All agents" : "Your agents"),
      el("button", { className: "main", onclick: () => { location.hash = "#/new"; } }, "New email agent")),
    ...changes.map((change) => card(change, change.removes ? "Waiting to be removed" : "Waiting to be published",
      el("a", { href: `#/change/${change.number}` }, admin ? "Review" : "Open"))),
    ...agents.filter((agent) => !changing.has(agent.name)).map((agent) => card(agent, "Published",
      agent.address && el("a", { href: `#/edit/${agent.name}` }, "Change"))),
    ...(agents.length || changes.length ? [] : [el("p", {}, "You have no agents yet. An email agent reads a mailbox, prepares replies and asks you before it does anything.")]),
  );
}

// The form

function showForm(form) {
  const isNew = !form;
  form ||= { displayName: "", description: "", instructions: "", dataClass: "internal", mailbox: {},
    tools: [{ name: "email_reply", requireApproval: true }], testAsk: "", testExpect: "" };
  const old = form.mailbox;
  const text = (value, attributes = {}) => el("input", { type: "text", value: value || "", ...attributes });
  const list = (values, placeholder) => text((values || []).join(", "), { placeholder });
  const split = (input) => input.value.split(",").map((part) => part.trim()).filter(Boolean);

  const displayName = text(form.displayName, { maxLength: 60, placeholder: "Support inbox" });
  const description = text(form.description, { maxLength: 300, placeholder: "Answers questions from customers" });
  const instructions = el("textarea", { value: form.instructions, maxLength: 20000,
    placeholder: "You answer emails from customers of our bakery.\nWe are open Monday to Saturday, 7:00 to 15:00.\nOrders for cakes need two days' notice." });

  // Mailbox
  const address = el("input", { type: "email", value: old.address || "", autocomplete: "off", placeholder: "support@example.com" });
  const password = el("input", { type: "password", autocomplete: "new-password", placeholder: isNew ? "" : "Leave empty to keep the current one" });
  const imapHost = text(old.imapHost, { placeholder: "imap.example.com" });
  const smtpHost = text(old.smtpHost, { placeholder: "smtp.example.com" });
  const username = text(old.username, { autocomplete: "off", placeholder: "Same as the address" });
  const known = Object.keys(PROVIDERS).find((key) => old.imapHost && PROVIDERS[key].hosts.imapHost === old.imapHost);
  const provider = el("select", {}, Object.entries(PROVIDERS).map(([key, { label }]) => el("option", { value: key }, label)));
  provider.value = known || (old.imapHost ? "other" : "gmail");
  const servers = el("div", {}, field("Server for reading (IMAP)", imapHost), field("Server for sending (SMTP)", smtpHost),
    field("User name", username));
  const providerHelp = el("p", { className: "quiet" });
  const folder = el("select", {}, [...new Set(["INBOX", form.folder || "INBOX"])].map((name) => el("option", { value: name }, name)));
  folder.value = form.folder || "INBOX";
  const checkResult = el("div");
  const readMailbox = () => {
    const { hosts } = PROVIDERS[provider.value];
    const typed = provider.value === "other"
      ? { username: username.value.trim(), imapHost: imapHost.value.trim(), smtpHost: smtpHost.value.trim(),
          authServer: old.imapHost === imapHost.value.trim() ? old.authServer : "" }
      : hosts;
    return Object.fromEntries(Object.entries({ address: address.value.trim(), ...typed }).filter(([, value]) => value));
  };
  // Google shows app passwords in groups of four, but the spaces are not part of them.
  const readPassword = () => (provider.value === "gmail" ? password.value.replaceAll(" ", "") : password.value);
  const check = action(el("button", { type: "button" }, "Test the connection"), checkResult, async () => {
    say(checkResult, "Connecting…");
    const { folders } = await api("/mailbox", { mailbox: readMailbox(), password: readPassword() });
    const chosen = folder.value;
    folder.replaceChildren(...[...new Set([...folders, chosen])].map((name) => el("option", { value: name }, name)));
    folder.value = chosen;
    say(checkResult, "It works. You can now choose any folder of this mailbox below.");
  });
  const showProvider = () => {
    const { help, link, unsupported } = PROVIDERS[provider.value];
    servers.hidden = provider.value !== "other";
    check.disabled = Boolean(unsupported);
    providerHelp.replaceChildren(unsupported ? "Microsoft accepts only a sign-in method that agents don't support yet." : help,
      link ? " " : "", link ? el("a", { href: link, target: "_blank", rel: "noopener" }, "Create an app password") : "");
  };
  provider.addEventListener("change", showProvider);
  address.addEventListener("change", () => {
    const found = DOMAINS[address.value.split("@")[1]?.trim().toLowerCase()];
    if (found) provider.value = found;
    showProvider();
  });
  showProvider();

  // Which emails
  const from = list(form.match?.from, "*@example.com, ana@example.org");
  const to = list(form.match?.to, "support@example.com");
  const subject = list(form.match?.subject, "order, invoice");
  const [automaticRow, includeAutomatic] = choice("checkbox", "Also read automatic emails",
    "For example invoices from no-reply addresses. They never get a reply.", { checked: Boolean(form.includeAutomatic) });
  const maxPerHour = el("input", { type: "number", min: 1, max: 200, value: form.maxPerHour || 20 });

  // Actions and approval
  const [privateRow, isPrivate] = choice("radio", NAME.internal, "The agent asks before anything leaves the platform.",
    { name: "data", checked: form.dataClass !== "public" });
  const [publicRow, isPublic] = choice("radio", NAME.public, "Allows actions without asking. Don't choose this if emails can hold personal data.",
    { name: "data", checked: form.dataClass === "public" });
  const tools = options.tools.map((tool) => {
    const chosen = form.tools.find((item) => item.name === tool.name);
    const [useRow, use] = choice("checkbox", tool.label, "", { checked: Boolean(chosen) });
    const [askRow, ask] = choice("checkbox", "Ask me first", "", { checked: !chosen || chosen.requireApproval !== false });
    askRow.classList.add("sub");
    const update = () => {
      const required = tool.approval[isPublic.checked ? "public" : "internal"];
      askRow.hidden = !use.checked;
      ask.disabled = required;
      if (required) ask.checked = true;
    };
    for (const input of [use, isPrivate, isPublic]) input.addEventListener("change", update);
    update();
    return { rows: [useRow, askRow], read: () => use.checked && { name: tool.name, requireApproval: ask.checked } };
  });

  const testAsk = el("textarea", { value: form.testAsk, placeholder: "Are you open on Sunday?" });
  const testExpect = text(form.testExpect, { placeholder: "Says that we are closed on Sunday" });
  const result = el("div");
  const save = action(el("button", { type: "button", className: "main" }, "Save and review"), result, async () => {
    if (PROVIDERS[provider.value].unsupported) throw new Error("Microsoft mailboxes don't work yet. Please choose another one.");
    const { number } = await api("/agents", { password: readPassword(), form: {
      name: form.name, displayName: displayName.value, description: description.value, instructions: instructions.value,
      dataClass: isPublic.checked ? "public" : "internal", mailbox: readMailbox(), folder: folder.value,
      match: { from: split(from), to: split(to), subject: split(subject) },
      includeAutomatic: includeAutomatic.checked, maxPerHour: Number(maxPerHour.value),
      tools: tools.map((tool) => tool.read()).filter(Boolean), testAsk: testAsk.value, testExpect: testExpect.value,
    } });
    location.hash = `#/change/${number}`;
  });

  const group = (title, help, ...children) => el("fieldset", {}, el("legend", {}, title), el("p", { className: "quiet" }, help), ...children);
  page.replaceChildren(
    el("h1", {}, isNew ? "New email agent" : `Change ${form.displayName}`),
    group("What it does", "Write as if you explain the job to a new colleague.",
      field("Name", displayName), field("Short description", description),
      field("Instructions", instructions, "Facts it may use, how it should sound, and what it should leave to a person.")),
    group("Mailbox", "The agent reads this mailbox and prepares replies in it.",
      field("Email address", address), field("Provider", provider), providerHelp, servers,
      field("Password", password, "Stored encrypted. Nobody can read it here again, not even you."),
      check, checkResult, field("Folder or label", folder)),
    group("Which emails", "Leave a line empty to accept all. Separate several values with commas.",
      field("From", from, "* stands for anything"), field("Sent to", to), field("Subject contains", subject), automaticRow,
      field("Most emails in an hour", maxPerHour)),
    group("What it may do", "How private is what reaches this mailbox?", privateRow, publicRow, el("h2", {}, "Actions"),
      ...tools.flatMap((tool) => tool.rows),
      el("p", { className: "quiet" }, "When it asks first, replies wait in your Drafts folder. Other actions wait in the folder “Agent … - to approve”: move one to “Agent … - approved” to allow it.")),
    el("details", {}, el("summary", {}, "Add a test email (optional)"), field("Example email", testAsk), field("What a good answer says", testExpect)),
    result,
    el("div", { className: "row" }, save, !form.published ? null : action(el("button", { type: "button", className: "bad" }, "Remove this agent"), result,
      async () => { location.hash = `#/change/${(await api(`/agents/${form.name}/remove`, {})).number}`; })),
  );
}

// One change: what the agent may do, the checks, and publishing

async function showChange(number) {
  const change = await api(`/changes/${number}`);
  const { form } = change;
  const { admin } = options.user;
  const label = (tool) => options.tools.find((item) => item.name === tool.name)?.label || tool.name;
  const rules = [["from", "from"], ["to", "sent to"], ["subject", "with a subject containing"]]
    .filter(([key]) => form.match?.[key]).map(([key, words]) => `${words} ${form.match[key].join(" or ")}`);
  const facts = {
    "Requested by": form.owner,
    Mailbox: `${form.mailbox.address || "None"}, folder ${form.folder || "INBOX"}`,
    "Mail servers": [form.mailbox.imapHost, form.mailbox.smtpHost].filter(Boolean).join(", "),
    Emails: `${rules.length ? `Only ${rules.join(", ")}` : "All"}${form.includeAutomatic ? ", also automatic ones" : ""}, at most ${form.maxPerHour || 20} in an hour`,
    "Asks first": form.tools.filter((tool) => tool.requireApproval).map(label).join("\n") || "Nothing",
    "Does without asking": form.tools.filter((tool) => !tool.requireApproval).map(label).join("\n") || "Nothing",
    Content: NAME[form.dataClass] || form.dataClass,
    Description: form.description,
    Instructions: form.instructions,
  };
  const status = el("div");
  const result = el("div");
  const publish = action(el("button", { type: "button", className: change.removes ? "bad" : "main" }, change.removes ? "Remove it" : "Publish"), result, async () => {
    await api(`/changes/${number}/publish`, { sha: change.sha });
    page.replaceChildren(el("h1", {}, change.removes ? "Removed" : "Published"),
      el("p", {}, change.removes ? "The agent stops within a few minutes." : "The agent starts within a few minutes and then checks the mailbox every minute. It also looks at emails from the last two days."),
      el("a", { href: "#/" }, "Back to the agents"));
  });
  const discard = action(el("button", { type: "button" }, "Discard"), result, async () => {
    await api(`/changes/${number}/discard`, {});
    location.hash = "#/";
  });
  const hash = location.hash;
  const showChecks = async (checks) => {
    publish.hidden = !admin;
    publish.disabled = checks !== "passed";
    if (checks === "waiting") {
      say(status, "Running the automatic checks. This takes about a minute.");
      await new Promise((resolve) => { setTimeout(resolve, 5000); });
      if (location.hash !== hash) return;
      const next = await api(`/changes/${number}`);
      if (next.sha !== change.sha) await showChange(number);
      else await showChecks(next.checks);
    } else if (checks === "failed") {
      say(status, "The automatic checks refused this agent. An administrator can see the reason on GitHub.", true);
    } else {
      say(status, admin ? "The automatic checks passed." : "The automatic checks passed. An administrator still has to publish it.");
    }
  };
  page.replaceChildren(
    el("h1", {}, change.removes ? `Remove ${form.displayName}?` : `Review ${form.displayName}`), status,
    el("section", { className: "card" }, el("dl", {}, Object.entries(facts).filter(([, value]) => value)
      .flatMap(([name, value]) => [el("dt", {}, name), el("dd", {}, value)]))),
    result, el("div", { className: "row" }, publish,
      change.removes ? null : el("a", { href: `#/edit/${form.name}` }, "Change"), discard));
  await showChecks(change.checks).catch((error) => say(status, error.message, true));
}

// Start

async function route() {
  const [, view, id] = location.hash.split("/");
  try {
    if (!options) {
      if (!(await signIn())) {
        page.replaceChildren(el("h1", {}, "Please sign in"), el("p", {}, "The builder uses your chat account. Sign in to the chat, then open this page again."),
          el("a", { href: "/login" }, "Sign in to the chat"));
        return;
      }
      options = await api("/options");
    }
    window.scrollTo(0, 0);
    if (view === "new") showForm();
    else if (view === "edit") showForm(await api(`/agents/${encodeURIComponent(id)}`));
    else if (view === "change") await showChange(Number(id));
    else await showList();
  } catch (error) {
    page.replaceChildren(el("h1", {}, "That didn't work"), el("p", { role: "alert" }, error.message), el("a", { href: "#/" }, "Your agents"));
  }
}

// After an update of the chat, its service worker reloads every page of this address that doesn't answer it.
// Without this answer, a half-filled form would be lost.
navigator.serviceWorker?.addEventListener("message", ({ data, source }) => {
  if (data?.type === "LC_SW_PING") source.postMessage({ type: "LC_SW_PONG" });
});

window.addEventListener("hashchange", route);
route();
