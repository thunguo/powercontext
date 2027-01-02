# Redacted Command & Session Demo (`#3604`)

- **Host**: Real Pi `0.82.1` CLI (`--mode rpc`) loading `integrations/pi/plugins/powercontext/extensions/powercontext.ts`
- **Server**: Real local PowerContext HTTP Server + SQLite database
- **Models**: Deterministic local HTTP fixture (`HostModelFixture`) for chat and memory extraction
- **Redaction**: Loopback ports, bearer tokens, temp workspace paths, and session UUIDs redacted.

## 1. Session 1: A -> Pause -> B -> Resume -> C

```text
> /pc capture status
Automatic prompt capture: active
Global config: enabled (POWERCONTEXT_PI_CAPTURE_PROMPTS=true)
Effective capture: active — eligible user prompts are captured as Sources.
Scope: current Pi session in this running plugin process only. Controls only the Pi plugin's automatic capture of user input; automatic recall, /pc search, and explicit saves keep working. Host history, model requests, and independent Gateway capture follow their own settings.

> We normally release on Wednesday
[turn completed; recalled + captured]

> /pc capture pause
Automatic prompt capture paused for this session.
Scope: current Pi session in this running plugin process only. Controls only the Pi plugin's automatic capture of user input; automatic recall, /pc search, and explicit saves keep working. Host history, model requests, and independent Gateway capture follow their own settings.

> /pc capture status
Automatic prompt capture: paused (this session)
Global config: enabled (POWERCONTEXT_PI_CAPTURE_PROMPTS=true)
Effective capture: inactive — inputs submitted while paused are skipped and will not be backfilled after resume.
Scope: current Pi session in this running plugin process only. Controls only the Pi plugin's automatic capture of user input; automatic recall, /pc search, and explicit saves keep working. Host history, model requests, and independent Gateway capture follow their own settings.

> What if we moved to Thursday?
[turn completed; recalled only, 0 Source writes]

> /pc search Wednesday
{"ok": true, "status": 200}

> /pc capture resume
Automatic prompt capture resumed for this session. Inputs submitted while paused will not be backfilled.
Scope: current Pi session in this running plugin process only. Controls only the Pi plugin's automatic capture of user input; automatic recall, /pc search, and explicit saves keep working. Host history, model requests, and independent Gateway capture follow their own settings.

> Friday is confirmed for the release
[turn completed; recalled + captured, B not backfilled]
```

## 2. Session 2 Isolation (after pausing Session 1 and running `new_session`)

```text
> /pc capture status
Automatic prompt capture: active
Global config: enabled (POWERCONTEXT_PI_CAPTURE_PROMPTS=true)
Effective capture: active — eligible user prompts are captured as Sources.
Scope: current Pi session in this running plugin process only. Controls only the Pi plugin's automatic capture of user input; automatic recall, /pc search, and explicit saves keep working. Host history, model requests, and independent Gateway capture follow their own settings.

> Session two release check
[turn completed; captured independently in Session 2]
```

## 3. Offline Local Status (Server Unreachable)

```text
> /pc capture pause
Automatic prompt capture paused for this session.
Scope: current Pi session in this running plugin process only. Controls only the Pi plugin's automatic capture of user input; automatic recall, /pc search, and explicit saves keep working. Host history, model requests, and independent Gateway capture follow their own settings.

> /pc capture status
Automatic prompt capture: paused (this session)
Global config: enabled (POWERCONTEXT_PI_CAPTURE_PROMPTS=true)
Effective capture: inactive — inputs submitted while paused are skipped and will not be backfilled after resume.
Scope: current Pi session in this running plugin process only. Controls only the Pi plugin's automatic capture of user input; automatic recall, /pc search, and explicit saves keep working. Host history, model requests, and independent Gateway capture follow their own settings.
```

## 4. Global Disable (`POWERCONTEXT_PI_CAPTURE_PROMPTS=false`)

```text
> /pc capture resume
Session capture is not paused, but automatic prompt capture remains inactive because it is disabled globally by POWERCONTEXT_PI_CAPTURE_PROMPTS=false. Resuming does not enable automatic writes.
Scope: current Pi session in this running plugin process only. Controls only the Pi plugin's automatic capture of user input; automatic recall, /pc search, and explicit saves keep working. Host history, model requests, and independent Gateway capture follow their own settings.

> /pc capture status
Automatic prompt capture: disabled (global config)
Session pause: not paused
Effective capture: inactive — automatic capture is disabled globally by POWERCONTEXT_PI_CAPTURE_PROMPTS=false, so no automatic writes occur even when resumed.
Scope: current Pi session in this running plugin process only. Controls only the Pi plugin's automatic capture of user input; automatic recall, /pc search, and explicit saves keep working. Host history, model requests, and independent Gateway capture follow their own settings.
```

## 5. Server HTTP & Stored Source Evidence

- **`POST /v1/context/prepare` queries received (5)**: `["We normally release on Wednesday", "What if we moved to Thursday?", "Friday is confirmed for the release", "Session two release check", "Ignored while globally disabled"]`
- **`POST /v1/sources/content` payloads received (3)**: `["We normally release on Wednesday", "Friday is confirmed for the release", "Session two release check"]`
- **Stored Sources in Scope before global-disable check (3)**: `["We normally release on Wednesday", "Friday is confirmed for the release", "Session two release check"]`
- **Stored Sources in Scope after global-disable check (3)**: `["We normally release on Wednesday", "Friday is confirmed for the release", "Session two release check"]`
