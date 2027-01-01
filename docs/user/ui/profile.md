# Profile

**Route:** `/profile` · Header avatar (not in the sidebar)

## What it is

Your personal account surface — especially **notification preferences** for new
approvals and similar events.

## What it is for

- Enable push / notification channels so My work items do not sit unseen
- [Link your own messenger](#link-a-messenger) and, with several, choose the one your notices
  and approvals go to
- Open [Oscar's settings](oscar.md#oscars-settings) with the **Oscar** tile
- Manage personal prefs without changing tenant settings

## Where you are in the flow

```text
You are an operator → ★ Profile (notify me) → My work when something waits
```

## What you do here

1. Open your avatar → Profile.
2. Enable notifications for approvals if offered.
3. Return to [My work](my-work.md) / [Office](office.md).

## Link a messenger

If your organisation runs an approval channel, everybody who may use Oscar can link their own
account under **Approval channels**.

1. Request a code. It is valid for 10 minutes, and only the newest one counts.
2. Send it to the bot in a **direct chat**. In a group it links nothing.

- **Linking gives no rights.** On the messenger you may do what you may do in oc8, and less if
  your role comes only from the sign-in (see [Access & roles](access-and-roles.md#on-a-messenger)).
- **Notices and approvals arrive on one messenger:** the one you choose, otherwise the one you
  last wrote from.
- **End a link** at any time, for example when you pass your phone on. After that nothing is sent
  there, and its buttons decide nothing.

What you can do there is in [Oscar on a messenger](oscar.md#oscar-on-a-messenger).

## Staying signed in

- After you sign in, oc8 keeps you signed in on that device for **30 days of
  inactivity**; each visit renews it. Your administrator can change or turn
  this off.
- **Sign out** in the avatar menu ends the session on this device only.
- **Auf allen Geräten abmelden** (sign out on all devices) in your profile
  ends this device at once and every other device **within an hour at most**:
  a device that is open right now keeps working until its current access
  expires (up to an hour) and then has to sign in again. Use it if you lost a
  phone or used a shared computer. The button shows only where oc8 keeps you
  signed in.
- The same happens when your password changes, when your second factor is
  reset, or when an admin removes you from the organisation.
- When you set up a second factor on a device, that device stays signed in;
  your other devices that only used a password have to sign in again.
- When you change your email, you sign in with the new one from then on. The page
  you changed it on may sign you out; your other devices stay signed in. When an
  administrator changes it, you sign in again on every device.

## Related

- [My work](my-work.md)
- [Users](users.md) (admins managing other people)
