# Make your own helpline

Azhai is a helpline in a box. The engine (calls, languages, menu, silence handling, saving, SMS,
call log) is the same for everyone. What makes a helpline *yours* is one folder per service, with
three plain text files. No code.

A clinic, a school office, a panchayat, a water supplier or a garage can each stand one up in an
afternoon: copy the template, write their own details, and point a Twilio number at it.

## The three files

| File | What it holds | Example |
|---|---|---|
| `prompt.md` | Who the agent is, how it should behave, the facts about you | "You are the receptionist of …", timings, prices, safety rules |
| `faq.yaml` | Questions callers ask, with your answers | "Do you deliver on Sunday?" → "Yes, every day, 7 to 11 am." |
| `manifest.yaml` | What the agent collects, where it is saved, what is sent | name, address, quantity; Google Sheet; SMS texts |

Write everything in English. The agent speaks to each caller in their language (Tamil, English or
Hindi) and stores the details in English, so your staff read one language.

## 1. Copy the template

```
python scripts/new_service.py school_office "Green Valley School office"
```

This makes `packs/school_office/` from `packs/_template/` (a working example: a panchayat line for
reporting street problems), gives it a free reference prefix (`GV1234`), and checks that it loads.

## 2. Write who the agent is: `prompt.md`

Keep it short and concrete. A good prompt has three parts:

1. **One line on the role:** "You are the phone assistant of Green Valley School's office."
2. **Rules:** be brief, one question at a time, what never to do (never promise a date, never give
   medical advice), and any safety rule ("if someone is in danger, tell them to call 112").
3. **Your details:** address, timings, fees. Mark demo data as fictional.

The agent only states facts found here or in the FAQ. It never invents them.

## 3. Write the answers: `faq.yaml`

```yaml
- q: What are the office timings?
  a: Monday to Friday, 9 am to 4 pm.
- q: Is there an admission fee?
  a: The application form is free. The office explains the fees at the visit.
```

Answers should be one or two sentences: they are read aloud on a phone. If a caller asks something
that is not here, the agent says honestly that it does not know and the office can tell them.

## 4. Say what to collect: `manifest.yaml`

The important parts:

```yaml
slots:                                    # what the agent asks for, one at a time
  - { name: parent_name, prompt: "May I have your name?", remember: true }
  - { name: class, prompt: "Which class is the admission for?", type: enum,
      values: [LKG, UKG, class 1, class 2, class 3] }
  - { name: visit_date, prompt: "Which day would you like to visit?", type: date, max_days_ahead: 14 }
  - { name: notes, prompt: "Anything else?", required: false }

menu:                                     # how callers ask for this service when one number has several
  name: { en-IN: "school admissions" }
  keywords: [admission, school, class, LKG, அட்மிஷன், பள்ளி]

statuses: ["New", "Called back", "Done"]  # the first is set on every request; staff change it in the Sheet
shape: order                              # order = take a request; slot = book a time from a calendar
storage: sheets                           # your Google Sheet is the record (or postgres)
fulfillment: [owner, notify, webhook]     # SMS to your team and to the caller; webhook = JSON to your system
confirmation_sms:
  en-IN: "Green Valley School: your visit for {{class}} on {{visit_date}} is noted. Ref {{ref}}."
owner_sms: "New admission enquiry {{ref}}: {{class}}, visit {{visit_date}}. {{parent_name}}, {{caller}}."
```

| Field | Meaning |
|---|---|
| `type` | `string` (default), `integer` (`min`, `max`), `enum` (`values`), `date` (`max_days_ahead`), `time` |
| `aliases` (enum) | everyday words for each value, in any language, and common mishearings: `aliases: { scooter: [scooty, activa, ஸ்கூட்டி] }`; the caller's word is saved as the value |
| `required: false` | the agent may skip it |
| `remember: true` | a returning caller is offered their last value ("Same address as last time?") |
| `{{name}}` in texts | the value the caller gave; `{{ref}}` is the reference, `{{caller}}` their number |
| `shape: slot` | appointments with opening hours and no double booking: copy the `schedule:` block from `packs/doctor` (several doctors) or `packs/car_service` (sessions with room for several) |

## 5. Switch it on and call

In `.env`:

```
AZHAI_PACK=water_can,school_office        # one number, a menu of services
AZHAI_OWNER_PHONES=school_office=+91XXXXXXXXXX
```

Then:

```
.\scripts\check.ps1                       # the checks still pass (scripts/check.sh on Linux/macOS)
uvicorn core.app:app --port 8000 --env-file .env
python scripts/call_me.py +91XXXXXXXXXX   # Twilio calls your phone
```

If a file has a mistake (an empty answer, an unknown slot type, a missing value), the server
refuses to start and says which file and which entry to fix.

## What you get without writing any code

- Tamil and English (add Hindi with `AZHAI_MENU_LANGUAGES=ta-IN,en-IN,hi-IN`), chosen by the caller by
  voice or keypad; English as the fallback when speech is hard to understand.
- Returning callers recognised by their number, and not asked the same questions again.
- Every request saved (Google Sheet or Postgres) with a status your staff update.
- SMS to the caller and an alert to your team, sent after the call, retried if they fail.
- Every request also POSTed as JSON to your own system (n8n, Make, MuleSoft…) if you set `AZHAI_WEBHOOK_URLS`.
- A `calls` tab: one row per call, including callers who hung up, so nobody is missed.
- Polite handling of silence, unclear speech and off-topic questions.

## Optional: call customers back when you cancel a booking

For appointment services (`shape: slot`) you can turn on a follow-up. When your staff set a booking's
status to **Cancelled** (in the Sheet's dropdown or in the database), Azhai sends the customer an SMS, then
calls them: it says sorry, offers the nearest free times and books the one they pick. Their other details
(name, which doctor) are carried over, so only the new time is asked.

It is off until you add this to `manifest.yaml` (the doctor and car service packs have it, with
`enabled: false`):

```yaml
rebook:
  enabled: true
  on_status: Cancelled          # the status your staff choose
  call: true                    # false = SMS only
  call_hours: "09:00-20:00"     # never text or call outside these hours
  sms:
    en-IN: "Clinic: sorry, your appointment {{ref}} on {{date}} at {{time}} had to be cancelled. We will call you."
  greeting:
    en-IN: "Hello {{patient_name}}, this is the clinic's AI assistant. Sorry, we had to cancel your appointment. Shall I book the nearest free time?"
```

Real calls also need `CALLS_ENABLED=1` in `.env` (real SMS need `SMS_ENABLED=1`); without them they are only
written to the log. Each cancelled booking is followed up once, and only if the appointment has not passed.
