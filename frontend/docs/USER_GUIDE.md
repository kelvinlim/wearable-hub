# Wearable Hub Users Guide

Wearable Hub is the researcher console for a study that collects wearable data.
You create a study, add participants, give each person a code, and they link the
account that belongs to their device. After that, data arrives on its own. You
review it here, and you can download it.

This guide is for research staff. Participants use a separate enrollment page,
described below. You do not need to know how the provider APIs work.

## Contents

- [How Wearable Hub works](#how-wearable-hub-works)
  - [Studies, staff, and subjects](#studies-staff-and-subjects)
  - [Wearable connections](#wearable-connections)
  - [How data is synced](#how-data-is-synced)
- [Signing in](#signing-in)
- [Creating or choosing a study](#creating-or-choosing-a-study)
- [Enrolling a subject](#enrolling-a-subject)
  - [Create the subject](#create-the-subject)
  - [What the subject sees](#what-the-subject-sees)
  - [After they link](#after-they-link)
- [Checking sync and viewing data](#checking-sync-and-viewing-data)
  - [The subjects list](#the-subjects-list)
  - [Coverage](#coverage)
  - [Daily detail and export](#daily-detail-and-export)
- [Study members and roles](#study-members-and-roles)
  - [Admin and member](#admin-and-member)
  - [What a superuser can do](#what-a-superuser-can-do)
- [Troubleshooting](#troubleshooting)

---

# How Wearable Hub works

Three pieces work together.

**This console** is where staff sign in. The sidebar is Studies, Subjects, and
About, plus this guide. Superusers also see Research staff and Google projects.
The header has the study you are working on (on Studies and Subjects), a
**Hide PHI** checkbox, the version, and dark mode. The console remembers the
page, the study, Hide PHI, and dark mode in this browser.

**The enrollment page** is what a participant opens. It is not this console.
About has a link, **Open subject enrollment page**, that opens it in a new tab.
The participant types the code you gave them and signs in with the account
tied to their wearable.

**The scheduler** runs beside the console. It is not a page you operate. It
keeps Fitbit and Oura data caught up when a live update is missed. Details are
under [How data is synced](#how-data-is-synced).

## Studies, staff, and subjects

A **study** is one project with one kind of device for everyone in it: Fitbit,
Garmin, or Oura. The device is chosen when the study is created and cannot be
changed later. A Fitbit study and a Garmin study are two studies.

**Research staff** are the people who can sign in. A superuser keeps that list.
Being on the list is not the same as belonging to a study.

A **subject** (the console also says participant) is one person in one study.
Staff can store two labels for them:

- **Study ID** — the identifier your study uses. It is not the study's name,
  and it is not the internal id (`su-` plus a number) the console uses when
  the Study ID is blank.
- **Label** — an optional short name for the wearable account, for your own
  notes. It is not read from the device.

A subject starts as **pending**. After they finish enrollment, status becomes
**registered** and the device chip says **linked**.

## Wearable connections

The participant links their own account. Wearable Hub does not ask them for a
password you can see, and it does not show you their provider login.

| Device | What the participant signs in with | How values arrive |
| --- | --- | --- |
| Fitbit | The Google account connected to the Fitbit | The app is notified that a day changed, then it reads that day's values |
| Garmin | Garmin Connect | Garmin sends the values |
| Oura | The Oura account | The app is notified, then it reads the values |

Fitbit here is the Google Health connection, not the older Fitbit website
login. On the enrollment page the participant signs in with Google.

Each subject gets one entry code for the study's device. The code is six
characters. It leaves out letters and digits that look alike (I, L, O, 0, and
1). Case does not matter when they type it.

## How data is synced

Fitbit notifications do not include the measurements. They only say that
something changed. Wearable Hub then reads that local day and stores a daily
summary (steps, sleep, heart rate, and the other columns you see) plus any
intraday detail the study has turned on.

Oura notifications do not include a date or the measurements. The app marks
today and yesterday to be read, then stores the same kind of daily summary.

Garmin sends the measurements themselves. There is nothing to pull. If you
need days that never arrived, a study admin requests a backfill and refreshes
later. See [Daily detail and export](#daily-detail-and-export).

A scheduler backs up Fitbit and Oura. It retries days that are still waiting
on a short timer. Overnight it also rechecks today and the two previous days
for every linked Fitbit or Oura device that is not archived. You do not start
that job from the console. If a recent day is still empty, a study admin can
pull it directly. See [Data looks stale or missing](#data-looks-stale-or-missing).

Daily heart rate is stored for all three devices. Heart-rate variability and
blood oxygen are included when the account shared them. Minute-level series
stay off until a study admin turns them on under the study's **Intraday
ingestion** settings. The switches are heart rate (downsampled), HRV (raw
sleep samples), SpO2 (downsampled), steps over time, and stress plus body
battery (Garmin).

If a subject has a collection window, days outside it are not requested.
The window is inclusive, in the participant's local dates, and either end can
be left open.

# Signing in

1. Open the researcher console.
2. Choose **Sign in with Google**.
3. Use the Google account whose email your team added.

The sidebar footer shows your name, your email, and either **Superuser** or
**Researcher**. A study admin still sees **Researcher** there. Admin and
member are per study, on that study's staff list, not in the footer.

Sign out with the icon beside your name.

If Google is accepted but Wearable Hub says the account is not set up, your
email is not on the staff list and you are not a member of a study. See
[Sign-in was refused](#sign-in-was-refused).

The console only shows studies you belong to. A superuser sees every study.
If the study list is empty, ask a study admin to add you, or a superuser to
add your email on Research staff.

# Creating or choosing a study

**Choose a study** from the list on Studies, or from the **Study** menu in the
header. The header menu is on Studies and Subjects. The selected study is the
one Subjects, export, and the staff list use.

**Create a study** only if you are a superuser. Under the study list, enter a
name, an optional description, and the device (Fitbit, Garmin, or Oura), then
**Create study**. The device line says it cannot be changed later. Put Fitbit
and Garmin participants in separate studies.

With a study selected, the panel on the right is that study.

Study admins (and superusers) can:

- Rename the study. The name is saved when you leave the field.
- Set **PI name** and **IRB approval #**.
- Turn **Intraday ingestion** on or off. Turning a series on does not backfill
  old days by itself. Pull or reprocess after you enable it if you need
  history. See [Daily detail and export](#daily-detail-and-export).

The same panel exports every subject in the study. See
[Daily detail and export](#daily-detail-and-export).

Superusers can also choose the **Google project** new Fitbit enrollments in
this study use. Changing it does not move people who already linked. Projects
are managed on **Google projects**.

# Enrolling a subject

Enrollment is a code, then the participant's own sign-in. You never type their
provider password.

## Create the subject

1. Select the study.
2. Open **Subjects**. You need to be a study admin or a superuser. Members can
   view the list but do not see **Add subject**.
3. Click **Add subject**.
4. **Study ID** is optional. Use your study's identifier, for example
   `EXAMPLE-01`. Do not put a name you would not want on a shared screen if
   Hide PHI will be off.
5. **Label** is optional. It is a note for the wearable account, not the
   Study ID.
6. The device shown is the study's device. You do not pick a different one.
7. Click **Create — generates entry code**.

The new row shows a chip with the device and the code, status **pending**, and
Linked **no**. Read the code from that chip. If the chip is missing, an admin
can issue one with the dashed **code** button on that row. A new subject
normally has a code already.

Give the participant the code and the enrollment page. From **About**, use
**Open subject enrollment page**.

Set the collection window before they have been wearing the device for long,
if the protocol has fixed dates. Use the pencil on the row (**Edit subject**).
You can set Study ID, label, and the start and end dates there. Leave a date
blank to leave that end open. The end cannot be before the start.

## What the subject sees

The enrollment page is separate from this console. It is headed **Thank you
for participating in University of Minnesota research**.

They are asked to:

1. Enter the code.
2. Sign in with the account connected to the wearable: **Google for Fitbit**,
   **Garmin Connect for Garmin**, or the **Oura account** for Oura Ring.
3. Review and approve sharing activity, sleep, and heart-rate data.

The page also tells them the study may receive blood oxygen, heart-rate
variability, and device information such as battery level and last sync, that
the data is used only by the research team for this study, and that taking
part is voluntary. They can stop later by contacting study staff or by
removing the app's access in Google, Garmin, or Oura settings. A link to the
privacy policy is on that page.

For a Fitbit study, the Google account must be the one the Fitbit uses. A
different Google account will not attach the watch.

If the code is accepted, the provider asks them to sign in and approve access.
When that finishes they see **You're enrolled**. The page names the device,
says it is linked to the study, and says there is nothing else to do — data
will sync automatically over the coming days. They can close the window.

## After they link

Refresh Subjects. The chip shows a check and **linked**, and status is
**registered**. The same code cannot be used again while the device stays
linked. The enrollment page then says **This code has already been registered**.

Data is not always on the row the same minute. The first sync follows the
provider, and the scheduler fills recent Fitbit and Oura days if a live
update is missed. The participant was told it can take days for data to
appear. For history before today, a study admin pulls or requests a backfill.

To link again later, revoke the device first (the ban icon on the chip in the
detail header). Revoke disconnects the account and **keeps** the data. The
chip returns to not linked, and the same code works again. Fitbit shows the
consent screen again, so they can approve the current permissions.

# Checking sync and viewing data

Open **Subjects** and select the study in the header. Click a row to open that
person's detail below the list. **List** and **Coverage** are the two views.
**Show registered** and **Show archived** apply to both, and this browser
remembers them.

**Show registered** keeps only linked participants. **Show archived** includes
people who have been archived. Archived people are hidden from the default
list. Their data is still there.

## The subjects list

| Column | What it means |
| --- | --- |
| Devices | Device and entry code. A check means linked. |
| Study ID | Your identifier. Blank if you did not set one. Hidden while Hide PHI is on. |
| Label | Optional account note. While Hide PHI is on, the cell shows `su-` and the internal number instead. |
| Battery | Percent, once a reading exists. Red when the status is Low or Empty, or the level is 20% or below. A dash means not linked, or no reading yet. |
| Data (7d) | How many of the last 7 days (today and the six before) have stored steps, calories, sleep, heart rate, or another daily value. Shown as bars and a count such as `4/7`. |
| Latest | **today**, **yesterday**, a count of days, the date, or **none**. |
| Collection window | Start and end, or a dash if you did not set one. |
| Status | **pending**, **registered**, or **revoked**, plus an **Archived** badge when they are archived. |
| Linked | **linked** or **no**. The list sorts linked-first until you click another column. |

**Stale**, in red beside the 7-day count, means the device is linked, today
falls inside the collection window (or there is no window), and the latest
stored day is missing or older than two days. A window that has not started,
or that has already ended, is not marked stale. No recent data is expected
then.

Click **Label**, **Status**, or **Linked** to sort.

Battery and the paired-device panel (model and last sync, on the detail view)
come from the device account. They update when a recent day is synced. If the
participant did not approve device information, those stay empty.

The pencil edits Study ID, label, and the collection window. The archive icon
hides a finished participant from the default list. It is reversible. A lock
instead of the archive icon means the device is still linked. Revoke it
before archiving. Restoring an archived person puts them back on the default
list. Export still works while they are archived.

## Coverage

Coverage is a calendar, one row per participant, weeks running Monday to
Sunday. Each day is three bands, top to bottom: heart rate, steps, sleep.
Dates are that participant's local day. Sleep is shown on the wake-up date.

Green is sufficient, amber is partial, gray is missing, and a hatch is not
expected (outside the collection window, before the participant was added, or
a future day). Days outside the range you picked are dimmed. The line under
the calendar states how much heart rate, steps, and sleep currently count as
sufficient. A stored step total of 0 is recorded data, not a missing day.

**Last 7 days** is the default. **All data** and **Custom** use the same
loaded calendar. Hover a day for the counts. Click a day to open that day's
series under the calendar, and use previous and next to move between days.

## Daily detail and export

The detail header repeats the device chip. Study admins see a ban icon on a
linked chip to revoke that device. Archived subjects are badged. A collection
window shows as **collect** with the dates.

The daily table lists one row per local day: steps, distance, calories,
floors, sleep, heart-rate average, resting heart rate, HRV, SpO2, active zone
minutes, MVPA, and a point count. Open a day for the intraday series and the
sleep stages when those were stored. If intraday heart rate, HRV, SpO2,
activity, or stress is off for the study, that series will not be there.

**Data management** on the detail view is where you download one person.

- Leave the dates blank to download everything, or set a start and end.
- **JSON** is the stored record. **CSV — daily** is one row per day.
  **CSV — points** is the intraday points.
- Hide PHI changes Study ID and label on screen and in CSV downloads. A JSON
  download still contains them. Do not treat JSON as a redacted file.

On **Studies**, **Study export** downloads everyone in the selected study, with
the same three formats and an optional date range. The button is
**Download all subjects**.

Study admins can also fill gaps, from **Data management**, while the subject
is not archived. Both dates are required.

- **Pull + consolidate** (Fitbit and Oura) reads that range now. A long range
  is pulled in pieces. Rows show up as each piece finishes. If a later piece
  fails, the earlier pieces stay.
- **Request backfill** (Garmin) asks Garmin to send the range again. Garmin
  spaces those requests out. The values come back through the normal update
  over the next several minutes. Refresh to see them.
- **Reprocess stored** (Garmin) rebuilds daily values from data already saved,
  without asking Garmin again. Use it after you turn on an intraday option.

Archived subjects can still be exported. Pull and backfill are turned off
until you restore them.

# Study members and roles

There are three levels. A superuser is a person. Admin and member are roles
on one study, so the same person can be an admin on one study and a member
on another.

## Admin and member

A study admin manages members from the **Research staff** card on the study
(Studies, with the study selected). Pick someone already on the staff list, or
**Add new researcher…** and enter their email. Choose **member** or **admin**,
then **Add / update**. Adding a new email creates a researcher who is not a
superuser. They can sign in with that Google account after you add them.
Remove someone with the trash icon on their row. That removes them from this
study. It does not delete their staff record.

| | Member | Study admin | Superuser |
| --- | --- | --- | --- |
| See a study | Only studies they belong to | Only studies they belong to | Every study |
| View subjects, coverage, and daily data | Yes | Yes | Yes |
| Export one subject or the whole study | Yes | Yes | Yes |
| Add or edit subjects, including the collection window | No | Yes | Yes |
| Revoke, pull, or request a backfill | No | Yes | Yes |
| Archive and restore | No | Yes | Yes |
| Add or remove study staff, and set admin or member | No | Yes | Yes |
| Rename the study, PI, IRB number, intraday switches | No | Yes | Yes |
| Create a study, or change its device | No | No | Create only. The device cannot be changed later. |
| Research staff page and Google projects | No | No | Yes |
| Permanently delete an archived subject | No | No | Yes |

Members do not see **Add subject**, the pencil, archive, revoke, or pull.
If a control is missing, you are a member of this study, or the subject is
archived.

## What a superuser can do

The footer reads **Superuser**. Two extra sidebar items appear.

**Research staff** is the sign-in allowlist. Add an email, and optionally mark
them superuser. The pencil edits first name, last name, email, and the
superuser flag. First and last name are the names you edit. The name Google
sends is updated every time they sign in, and is not the field you edit.
Changing the email changes the Google account they must use. The old account
stops matching. Removing a person takes them off the allowlist. It does not
delete study data.

You cannot turn off your own superuser role, and you cannot delete your own
staff row.

**Google projects** is the Google Cloud project a Fitbit study enrolls under.
On the study panel, **Google project** chooses it. **Global default** uses the
installation default. Changing the project affects new enrollments only.
People who already linked keep the project that issued their access.

**Create study** is described above. Superusers are not limited to studies
they were added to.

**Permanent delete** is the trash icon on an archived row, and only on an
archived row. It is three steps:

1. A warning with how many daily rows and intraday points will be destroyed,
   and buttons to download JSON or CSV first. Revoke keeps the data. Delete
   does not.
2. Type the Study ID. If there is no Study ID, or Hide PHI is on, type the
   internal id (`su-` and the number). The server accepts either the Study ID
   or that internal id.
3. Check the box that you have exported or do not need the data. Delete stays
   disabled for a short pause after you check it.

The person must already be archived, and must not still be linked. A delete
that skips those steps is rejected.

# Troubleshooting

## Sign-in was refused

**This Google account is not set up for Wearable Hub yet.** The Google login
worked. The email is not on Research staff and is not a member of a study.
Ask a superuser to add the email, or a study admin to add you to the study.
If you have more than one Google account, sign in again with the one the team
registered. The error page shows the email Google just used.

You return to the sign-in card with **Back to sign in**.

## The entry code was rejected

The enrollment page shows one of these:

| Message | What to do |
| --- | --- |
| Invalid entry code | The code does not match a chip. Check the characters with the subject. The code is not case-sensitive. It will not contain I, L, O, 0, or 1. |
| This code has already been registered | That device is already linked. Revoke it before they use the code again. |
| This participant is no longer accepting devices | The subject is archived. Restore them before they enroll. |
| Could not start Garmin authorization | Garmin did not start the sign-in. Try the code again in a few minutes. If it keeps failing, ask whoever runs the installation. |
| Authorization denied | The participant cancelled or refused the provider prompt. They can open the enrollment page and enter the code again. |

## Data looks stale or missing

Work down this list.

- **Not linked.** Pending subjects have no data yet. Finish enrollment.
- **Just enrolled.** The participant is told sync can take days. The scheduler
  rechecks recent Fitbit and Oura days on its own. Wait, then refresh.
- **Stale badge.** Linked, in the collection window, and nothing stored in the
  last two days. Confirm the device was worn and charged. A study admin can
  **Pull + consolidate** (Fitbit or Oura) or **Request backfill** (Garmin) for
  the missing dates.
- **Outside the collection window.** Those days are skipped on purpose.
  Coverage hatches them as not expected. Widen the window with the pencil if
  the dates are wrong.
- **Archived.** Pull and backfill are off. Export still works. Restore the
  subject to sync again.
- **Intraday series empty.** The study switch for that series is off, or it
  was turned on after those days were saved. Enable it, then pull (Fitbit or
  Oura) or **Reprocess stored** (Garmin).
- **No SpO2, HRV, or battery.** The account may not have shared those. Revoke
  and have them link again with the same code so they can approve the current
  permissions. If they still do not appear, ask a superuser to check **Health
  scopes** on the study's Google project.
- **Pull says to pick both dates.** Start and end are both required, and the
  end must be on or after the start.
- **A long pull stopped part way.** Read the message on the detail view. Days
  that finished are already saved. Retry from the date it names. If the
  provider timed out, try a shorter range.
- **Garmin backfill seems to do nothing.** The request was queued. Garmin
  sends the data over the following minutes. Refresh. It is not a live pull.

## Archive, revoke, and delete

**Revoke** disconnects the wearable and keeps every stored day. Do this before
archive if the row shows a lock.

**Archive** hides them from the default Subjects list. Turn on **Show
archived** to see them, export them, or restore them. Archive is refused
while the device is still linked.

**Delete** is permanent, superuser only, and only after archive. See
[What a superuser can do](#what-a-superuser-can-do).

## Hide PHI

**Hide PHI** in the header blanks Study IDs and account labels on screen, for
a screenshare or someone looking over your shoulder. The list shows the
internal `su-` id in the label column so rows stay distinct. CSV downloads
follow the same rule. JSON downloads do not. They still contain the Study ID
and the label.

Hide PHI does not change what is stored, and it does not change who can open
the study.

## Other questions

**The footer says Researcher, but I am an admin.** That line is only
Superuser or Researcher. Your admin role is on the study's Research staff
card.

**I cannot see Research staff or Google projects.** Those pages are
superuser-only. A study admin adds people from the staff card on the study,
not from the Research staff page.

**I cannot change Fitbit to Garmin.** The device is fixed when the study is
created. Create another study.

**Where are release notes?** **About** shows what changed in each version,
and the version number in the sidebar and the header.
