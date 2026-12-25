# rrm web: user guide

For everyone who works with rrm in the browser: reviewers, project administrators and server administrators.
To install, operate, integrate with or change rrm, see the [developer guide](WEB_DEVELOPER_GUIDE.md).

**Contents**

- [What rrm does](#what-rrm-does)
- [Getting started](#getting-started)
- [Review results](#review-results)
- [Follow the work](#follow-the-work)
- [Your account](#your-account)
- [Set up a project](#set-up-a-project)
- [Change how a project behaves](#change-how-a-project-behaves)
- [Look after a project](#look-after-a-project)
- [Administer the server](#administer-the-server)
- [Troubleshooting](#troubleshooting)

## What rrm does

rrm watches your repositories and bug trackers. It reviews pull requests, checks new issues for duplicates, and drafts a reply. **You decide what gets posted**: a result waits in the review queue until someone approves it, unless a project administrator turned on automatic publishing.

1. A pull request or issue arrives.
2. rrm analyses it and writes a draft.
3. You read the draft, change it if needed, then approve or drop it.
4. rrm posts what you approved.

Words used in the app:

| Word | Meaning |
|---|---|
| Forge | Where your code or issues live: GitHub, GitLab, Forgejo, Gitea, Bitbucket, Gerrit, Azure DevOps or Bugzilla |
| Project | One repository or bug tracker that rrm works on |
| Result | A draft waiting in the review queue: a pull request review or an issue triage |
| Finding | One problem a review points out |
| Verdict | The conclusion of a review: approve, comment or request changes |
| Triage | Checking a new issue for duplicates, missing information and fitting labels |
| Needinfo | A Bugzilla flag that asks the reporter for information |

## Getting started

### Sign in

Use your username and password. Your server may also offer **Sign in with a passkey** or **Sign in with single sign-on**. Company directory (LDAP) users sign in on the normal form. If you use two-factor authentication, enter the code from your app, or one of your recovery codes, in the **Authentication code** field.

If someone sent you an invitation link, open it and choose a username and password. You are signed in at once, with the project and role from the invitation. If you already have an account, or your server offers single sign-on, choose to sign in instead, then select **Join project**.

Ten failed sign-ins within five minutes lock the account name and your address for a while.

### Find your way

| Page | Use it to |
|---|---|
| **Overview** | See what needs you, and recent activity |
| **Review queue** | Read, edit, approve or drop results |
| **Workflow** | See where each project's results are, and which rules apply |
| **Needinfo** | Follow up on Bugzilla reports that wait for their reporter |
| **Projects** | Open a project, start work by hand, change settings |
| **Jobs & events** | See what rrm is doing and why something failed |
| **Notifications**, **Users & teams**, **Audit log** | Administer the server (global administrators only) |

The user menu holds your account, **Theme**, **Language** (English, German, French, Spanish) and **Sign out**. It is under your name at the foot of the sidebar, or under your initial at the top right on a small screen, where **Menu** opens the navigation. Theme and language are remembered per browser.

Pages update by themselves while they are open.

### What your role allows

| Role | You can |
|---|---|
| **member** | See only the projects you have a role on. People who sign up with an invitation get this |
| **viewer** | Look at all projects, results and jobs |
| **approver** | Also approve, drop, edit and assign results |
| **admin** | Do everything, including projects, users and notifications |

You can also have a role on a single project, directly or through a team. The higher role counts there. A *project administrator* manages the settings, members and jobs of that project, but cannot create or delete projects or manage users.

If a button described here is missing, your role does not include it.

## Review results

### Start from the overview

![Overview: counts of assigned, waiting and failed results above the "Needs you" list](images/overview.png)

**Needs you** lists up to 50 results, most urgent first: assigned to you, escalated, overdue, waiting for approval, unassigned, or failed to publish. Select one to open it. **Activity & analytics** has charts of the last 30 days, decision times and how results were treated.

### Read a result

![Review queue: the inbox on the left, the selected review with its findings on the right](images/review-findings.png)

The queue shows the inbox beside the selected result. On a phone, tap a result to open it and **List** to go back.

| Tab | What it shows |
|---|---|
| **Findings** | Pull requests: the summary and every finding |
| **Triage** | Issues: possible duplicates, suggested labels and, with a language model, a technical assessment |
| **Diff** | Pull requests: the reviewed changes, with each finding under its line |
| **Draft** | The text, labels and close action that will be posted |
| **History** | Who decided and when, and what changed since the previous review |

![Diff tab: each finding is shown under the line it is about, with Dismiss and Edit](images/review-diff.png)

> [!IMPORTANT]
> Check the claims before you approve. A technical assessment is based on the issue text and similar issues. rrm did not read your source code or reproduce the bug.

A notice saying **Held for review** means the result will not be published automatically, either because the submitted text looks like it tries to steer the model, or because a second model disagreed. Read it with extra care.

### Correct a result

- **Wrong finding:** choose **Dismiss**. It disappears from the message. **Restore** brings it back.
- **Badly worded finding:** choose **Edit**.
- **Message or labels:** change them in **Draft**, then choose **Save draft**. Unsaved changes survive while you move between results in the same tab, but not a reload.
- **Wrong duplicate:** in **Triage**, choose **Mark as duplicate** beside the right issue, or **Not a duplicate**. This rewrites the draft, the labels and the close action.

If you edited the message yourself, dismissing or editing a finding leaves your text alone. Check that the draft still matches.

### Decide

- **Approve & publish** posts the result. The button reads **Approve** when more than one approval may be needed or the result can close an issue. The confirmation tells you when the issue will be closed.
- **Drop** discards the result. Nothing is posted.
- **Retry** posts a failed result again. Steps that already succeeded are not repeated.

If the project needs several approvals, each approver votes once and the last vote publishes. Changing the message, labels or close action clears the votes.

**Assign to me** and **Assign to…** show who takes care of a result. Assignment does not restrict who may approve.

**Re-review** (project administrators) asks for a fresh result, which appears as a new item. New commits do the same when the project re-reviews updates. The newer result replaces undecided older ones.

### Work through many results

- **Pending**, **Mine**, **Failed** and **All** switch the list. **Filters** narrows it by status, project, assignee or date. **Save this filter** keeps a filter under a name, for you only.
- Tick results to **Approve selected**, **Drop selected** or **Add labels**, up to 200 at once. Save or discard your drafts for them first.
- **Queue changed · Refresh** appears when something changed in the background. Your selection and drafts are kept.

| Key | Action |
|---|---|
| `j` / `k` | Next / previous result |
| `Enter` | Open the draft |
| `x` | Tick the result |
| `a` / `d` | Approve / drop the ticked results, after a confirmation |
| `/` | Search |

Shortcuts do nothing while you type in a field.

### Ask for a review from the pull request

Write a comment whose first line is `/rrm review` on the pull request. rrm reviews the whole change again. On GitHub only owners, members and collaborators can do this. The project must receive comment events and allow the command.

## Follow the work

### Workflow

![Workflow page: a project's results in the stages analysing, awaiting a decision, publishing and published, with its rules below](images/workflow.png)

**Workflow** shows, per project, how many results are being analysed, wait for a decision, are being published, or were published in the last seven days. Select a number to see those items. The project's rules are listed below in plain sentences.

### Needinfo

**Needinfo** lists Bugzilla requests that still wait for the reporter, oldest first. A request leaves the list when the reporter answers or the bug is closed.

| State | Meaning |
|---|---|
| waiting | The reporter was asked; nothing else happened |
| reminder queued | A reminder waits in the review queue |
| reminded | The reminder was posted |
| close proposed | Closing as `INCOMPLETE` waits in the review queue |
| reminder failed, close failed | Posting failed; open the item to retry |

Global administrators can open **Manage needinfo**, tick requests and then:

| Action | Effect |
|---|---|
| **Send reminder to selected** | Sends the reminder now, whatever the schedule says |
| **Close selected as incomplete** | Closes the bugs now, whatever the schedule says |
| **Drop pending reminders** | Withdraws undecided reminders and close proposals |
| **Snooze selected…** | Pauses the scheduled reminder and closing for some days; `0` lifts the pause |
| **Set reminder message…** | Uses another text for these requests; leave it empty for the project's text |
| **Reassign selected…** | Asks another Bugzilla user instead, immediately |
| **Add**, **Show**, **Export** or **Delete audit notes** | Keeps the reason for a decision with the request |

Sending and closing still respect the project's dry run and number of approvals.

### Jobs & events

- **Jobs**: every review, triage and sync. Open one to read its log and error.
- **Events**: what the forges reported.
- **Deliveries**: every webhook request, with the reason when it was ignored or rejected.

Project administrators can open **Manage jobs & deliveries**:

- **Retry** a failed or cancelled job.
- **Cancel** a queued job. A running job cannot be stopped.
- **Run next** moves a queued job to the front.
- **Run now** starts a queued job at once, even when automatic processing is off.
- **Redeliver selected** runs stored webhook requests again.

## Your account

Open your account from the user menu.

- **Desktop notification**: tells you about new results while the rrm tab is in the background. It needs an open rrm tab.
- **Change your password**
- **Two-factor authentication**: scan the code with any authenticator app. Keep the ten recovery codes somewhere safe; they are shown once and each works once.
- **Passkeys**: sign in with your device or a security key instead of a password. The list shows the algorithm of each one: `ML-DSA` passkeys are safe against quantum computers, `ES256` ones are not. The browser picks ML-DSA when it, your device and the server support it. A passkey keeps its algorithm; to change it, remove the passkey here and on the device, then add it again.
- **API tokens**: for scripts and the command line. A token can do what you can do and is shown once.
- **Signed-in sessions**: sign out other browsers.

## Set up a project

Global administrators create projects under **Projects → Manage projects → New project**.

![New project wizard at its third step, "What it does"](images/new-project.png)

1. **Project**: where the project and its issues live. Pick the forge, name the repository, and enter an access token.
2. **Pull requests**: in the same place, or on another forge (for example issues on Codeberg, pull requests on GitHub).
3. **What it does**: review pull requests, triage issues, or both, and who decides.
4. **Needinfo**: only for Bugzilla projects that triage issues.
5. **Model**: `heuristic` needs no model or key but gives simple, rule-based results. For the others, enter the model and, if required, the API key.
6. **Connect**: check the summary, create the project, then connect the forge.

> [!TIP]
> Keep a person deciding at first. **Dry run** in the project settings goes further: rrm then never posts anything, even after approval.

### Give rrm access

The token needs to read pull requests and issues, and to write comments and labels. It should belong to a bot account; enter that account's name as **Bot login** in the settings so rrm ignores its own comments.

On GitHub you can use a **GitHub App** instead: enter its App ID, installation ID and private key. rrm then acts as the app, with only the app's permissions. The bot login is `<app>[bot]`, and the server needs the `openssl` program.

### Connect the forge

The forge must tell rrm about new work. Use one of these:

- **Webhook, automatic:** open the project's **Administration** tab and choose **Register webhook on forge**. The token needs permission to manage webhooks (`admin:repo_hook` on GitHub).
- **Webhook, by hand:** copy the URL and secret from **Settings → Webhook** into the forge.
- **Polling:** if the forge cannot reach the rrm server, set **Settings → Behaviour → Polling and sync → Poll the forge every (minutes)**.

| Forge | Where | Events to choose |
|---|---|---|
| GitHub | Settings → Webhooks; content type `application/json` | Pull requests, Issues |
| GitLab | Settings → Webhooks; use the secret token | Merge requests, Issues |
| Forgejo, Gitea | Settings → Webhooks; content type `application/json` | Pull request, Issues |
| Bitbucket Cloud | Repository settings → Webhooks | Pull request created, updated, merged, declined |
| Gerrit | Webhooks plugin | `patchset-created`, `change-merged`, `change-abandoned`, `comment-added` |
| Azure DevOps | Project settings → Service hooks → Web Hooks | Pull request created, updated, commented on |
| Bugzilla | No webhooks: use polling | |

Also choose comment events if you want `/rrm review` or replies by the author to work.

If pull requests and issues are on different forges, the issue forge gets its own URL, which ends in `/issues`. **Register webhook on issue forge** sets it up.

What differs between forges:

- **Bitbucket Cloud**: pull requests only; Bitbucket retired its issue interface.
- **Gerrit, Azure DevOps**: pull requests only. rrm comments but never votes. Set the webhook up by hand.
- **Gerrit**: the token is `user:HTTP-password`, and a proxy must add the `X-Webhook-Token` header.
- **Azure DevOps**: the repository is `project/repository` and the host is `https://dev.azure.com/<organisation>`.

### Bugzilla

1. Enter the server address without `/rest`, for example `https://bugzilla.samba.org`.
2. Create an API key in Bugzilla under **Preferences → API Keys** and paste it. Reading public bugs may work without one; posting does not.
3. Choose **Test connection & load products** and pick the exact product.
4. In **What it does**, set how often to poll, which statuses to triage (for example `NEW, UNCONFIRMED`) and which owners count as unassigned.

With statuses or owners set, bugs that already exist are triaged too, a few per poll and newest first. With neither, the first poll only notes what is open and later polls triage new bugs.

rrm writes labels to the bug's whiteboard as `[label]`. A bug closed as a duplicate is resolved `DUPLICATE`.

### Teach it your history

On the project's **Overview** tab choose **Sync issues**. rrm reads existing issues so it can recognise duplicates. Nothing is triaged or posted. To keep the memory fresh, set **Auto-sync issues every (hours)** in the settings.

On the same tab, **Poll now** looks for work at once, and **Run** reviews or triages one item by its number.

## Change how a project behaves

Open the project and choose **Settings**.

![Project settings: sections at the side, the Behaviour rules folded, and the save bar below](images/project-settings.png)

**Save** stays visible and names the section that needs attention. The rules below are under **Behaviour**; each has a short explanation in the app.

### Common goals

| I want to… | Set |
|---|---|
| Try rrm without posting anything | **Publishing → Dry run** |
| Publish some results without approval | **Publishing → PR reviews** or **Issue triage** to `auto` |
| Always have a person look at some files | **Publishing → Always require approval for paths** |
| Skip bots, labels or drafts | **What to process → Ignore authors**, **Ignore labels**, **Skip draft PRs** |
| Not review documentation changes | **What to process → Skip PRs touching only these paths** |
| Get fewer, more important findings | **Findings and verdicts → Minimum severity** |
| Stop one kind of finding | **Findings and verdicts → Ignored finding patterns**, or **Suppress dismissed patterns after** |
| Teach the reviewer our house rules | **Findings and verdicts → Review guidelines** and **Per-path rules** |
| Limit model spending | **Publishing → Daily LLM calls**, **tokens** or **spend limit** |
| Need two people to approve | **Publishing → Approvals required** |
| Share work between reviewers | **Publishing → Assign new results to** |
| Be told about late decisions | **Publishing → Decision SLA (hours)** and a notification channel |
| Ask reporters for missing details | **Issue triage → Ask for missing information** |

### When results are published automatically

Automatic publishing is off by default. With it on, some results still wait for a person:

- Pull request reviews with a verdict not listed in **Auto-publish verdicts**, with more findings than **Auto-publish max findings**, or touching a protected path.
- Duplicates below **Auto-publish min confidence**, or below **Auto-close min confidence** when the issue would also be closed. Confidence applies to duplicates only, not to pull request reviews or other issues.
- Results that close an issue when **Approvals to close an issue** is above 1.
- Triage with a technical assessment.
- Anything marked **Held for review**.
- Reminders, close proposals and suspected spam.

### Verdicts

By default rrm may comment or request changes, but not approve. Change **Findings and verdicts → Allowed verdicts** to allow more. A verdict that is not allowed is posted as a comment.

### Reviews

These are in the groups **Review context** (what the model reads), **Findings and verdicts**, **Review comments** and **Reviewers and labels**.

| Setting | Effect |
|---|---|
| **Inline comments** | Posts findings on the changed lines. A finding the forge refuses goes into the review text |
| **Suggested changes** | Adds one-click fixes on GitHub and GitLab. Check them; rrm does not test them |
| **Incremental re-review** | After a push, reviews only the files that changed |
| **Repository context** | Also shows the model the full changed files and likely tests. Costs more |
| **CI context** | Tells the model which checks fail, and lists them in the review |
| **Patch hygiene checks** | Notes long or empty commit subjects, trailing whitespace and conflict markers |
| **Check linked issues** | Flags a "fixes #N" that is already closed or looks unrelated |
| **Suggest reviewers** | Names past contributors on the same topics; **Request suggested reviewers** also asks them |
| **PR label rules** | Adds labels by changed file, for example `area/docs:docs/*` |
| **Learn from author replies** | Records when the author answers "fixed" or "won't fix" |

### Issues

| Setting | Effect |
|---|---|
| **Duplicate threshold** | How similar two issues must be. The **Administration** tab can suggest a value |
| **Duplicate action** | Comment, also label, or also close |
| **Also look for duplicates in projects** | Compares with other projects. Their issue titles appear in comments, so list public projects only |
| **Label vocabulary** | The only labels the model may suggest |
| **Priority rules** | Adds a label by keyword, for example `priority-high:crash` |
| **Spam handling** | Proposes a label, or closing. It is a simple check, so expect mistakes |
| **Nudge after (days)** | Proposes a reminder on idle issues, and later closing |

For Bugzilla the **Needinfo** section sets when to remind the reporter and when to propose closing. Reminders and closings always wait for approval.

### Deadlines, assignment and escalation

- **Assign new results to**: each new result goes to the listed person with the fewest pending ones.
- **Escalate to** and **Escalate after (hours)**: a result still undecided after that time is handed to one of these people, once.
- **Decision SLA (hours)**: a late result is marked overdue and reported once. The clock runs at night and on weekends too.

### The model

Under **Settings → Model**, choose the provider, model and key. A preset fills in everything except the key; later changes to the preset do not affect the project.

- **Review lenses**: review from several angles, such as `security` or `tests`, and merge the results. Each lens is a separate model run.
- **Second-opinion model**: keeps only findings that two models agree on. Doubles the cost.
- **Prices**: enter the price per million tokens to see what the project spends and to limit it.

If you administer only this project, changing the forge server or the model address also needs a token or key for the new one, unless the model address comes from a preset. New addresses must be public. An address set by a server administrator or a preset cannot be edited; choose another preset or provider instead.

## Look after a project

Project administrators find these on the **Administration** tab.

- **Test connection** checks the saved server, repository and credentials.
- **Redeliver webhooks** runs stored webhook requests again, for example after you enabled reviews. You see how many before anything runs. Prefer *failed*, *ignored* or a date range; **Redeliver ALL webhooks** also repeats work that is already done.
- **Project roles** gives someone a role on this project only.
- **Invitations** creates a link for joining this project. Choose the role, how many people can use it and how long it is valid. The link is shown once. People with an account sign in and join; others create an account that sees only the projects it has a role on. Accounts that single sign-on or a directory creates get the server's default role instead: **member** too, unless the server is set up differently. **Revoke** stops a link; people who already used it keep their access. A link also stops working when its creator is no longer an administrator of the project. A link for several people lets one person create several accounts, so avoid it for approvers if results need more than one approval.
- **LLM usage** shows calls, tokens and cost.
- **Duplicate threshold tuning** suggests a threshold from your past decisions. It needs at least ten.
- **Policy backtest** shows what a changed setting would have done to past results. Nothing is saved.
- **Export settings** saves the configuration to a file, without credentials.
- **Erase a person…** removes someone from the project's memory, history and queue. Already published comments and existing backups are not changed.
- **Delete project** (global administrators) removes the project and all its data. Backups are not changed.

The **Overview** tab has a **Release notes draft** of recently reviewed pull requests. It does not know whether they were merged, so check it before use.

## Administer the server

These pages are for global administrators.

### Users and teams

**Users & teams → Add user…** creates an account with a password and a role. The role starts as **member**, which sees only projects where you give it a role; choose **viewer** or higher for someone who should see all projects. Project administrators can also [invite people](#look-after-a-project). With single sign-on or a directory, accounts appear at the first sign-in. The last administrator cannot be demoted or deleted.

A **team** gives its members a role on all of the team's projects. Choose the team in each project's settings. A team can limit the number of projects and the daily model tokens. Deleting a team keeps its projects.

### Notifications

Under **Notifications → Manage notification channels → Add channel…**, choose Slack, e-mail, a webhook, Jira or Linear, then the project and events:

- a result waits for a decision, was posted, or could not be posted
- a job failed
- a result is overdue or was escalated
- the scheduled summary (also set **Digest** in the project's settings)

Use **Test** to check a channel. E-mail works only if the server has mail settings. Jira and Linear get a new ticket for every event, so choose few events.

### Model presets

**Projects → Manage projects → Model presets** keeps reusable model setups. Presets never contain API keys. A preset may use an address on your internal network: project administrators can then use that address, but not change it. Export and import copy them between servers.

### Import a project

**Manage projects → Import project…** creates a project from an exported settings file. Add its token afterwards.

### Audit log and cleanup

**Audit log** shows who did what, and can be searched and exported. **Retention cleanup** deletes old finished data now instead of waiting for the hourly run. Pending, approved and failed results are never deleted.

## Troubleshooting

| Problem | What to check |
|---|---|
| Nothing appears in the queue | **Jobs & events → Deliveries**. No entry: the forge does not reach rrm. *Rejected*: usually a wrong secret. *Ignored*: the reason names the setting |
| The work arrived but there is no result | **Jobs & events → Jobs**: open the job and read its log |
| "No local background worker is running" | Ask whoever runs the server, or start jobs with **Run now** |
| Jobs wait until midnight | The daily limit for calls, tokens or cost is used up. It resets at midnight UTC |
| A result was approved but not posted | Open it under **Failed**. Also check whether **Dry run** is on, or another approval is missing |
| Duplicates are missed | Run **Sync issues** first, then check the threshold |
| The first poll found nothing | It only notes what is already open. Use **Run** for one item |
| A setting changed but old items did not | Choose **Re-review**, or redeliver the webhooks |
| You are locked out of two-factor | Use a recovery code |
| A button is missing | Check [what your role allows](#what-your-role-allows) |
