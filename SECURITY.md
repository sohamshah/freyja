# Security policy

Freyja runs an AI agent on your Mac with access to your files, your shell, your browser and, if you connect it, your Slack. Security bugs matter here, so please report them privately.

## Reporting a vulnerability

Use GitHub's private reporting: open the repository's **Security** tab and choose **Report a vulnerability**. Please do not open a public issue, pull request or discussion for a security bug.

Include what you can:

- what an attacker can do, and what they need first (for example, a web page the agent reads, a Slack message, or a local process);
- steps or a proof of concept;
- the commit or app version you tested.

## What to expect

- We confirm we got the report within 3 working days.
- We send a first assessment within 10 working days.
- We fix critical issues as fast as we can and tell you when the fix ships. We credit you in the advisory unless you ask us not to.

## Scope

In scope: the desktop app, the Python bridge and engine, the Slack gateway, the scheduler, the native module, and how any of them handle API keys, tokens and session data.

Especially interesting: prompt injection that runs a tool without approval, ways to read or send your keys, renderer script injection, and anything that lets another Slack user act as you.

Out of scope: bugs in model providers, Slack or GitHub themselves, and attacks that need full control of your user account first.

## Your keys

Freyja uses your own API keys and keeps them in `~/.freyja/.env` on your Mac. Never paste a key into an issue, a log or a screenshot. If you think a key leaked, revoke it with the provider first, then report how it leaked.
