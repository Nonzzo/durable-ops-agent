# Case study: can this agent be killed at any moment?

**The system:** an agent that gets an alert, finds the bad release, asks a person to approve a rollback, applies it and
checks that it worked. I built it as a test bed, and killed it on purpose on a real local Kubernetes cluster. This is not
customer data.

## Before and after

| Problem | Before | After |
|---|---|---|
| The agent dies just after the rollback, before recording it | The broken version comes back, 20 of 20 times. With a workflow engine (Temporal) added: 20 of 20 | 0 of 20: the retry sees its own change and stops |
| A worker freezes, another finishes the job, then the first wakes up | Broken again, 20 of 20 times, after the agent reported "fixed". With Temporal: 7 of 20 | 0 of 20: the late write is recognised as already done |
| A genuine approval, but the plan is labelled with the wrong versions | The broken version was put back | Refused just before the write |
| The worker dies while a fix waits for approval | Nothing showed it | Alert within a minute, then fixed with the runbook |
| The model provider answers only "too busy" | The agent used up its tries in 6 seconds | 6 calls over 44 seconds, then a person is called |

Across all the moments I tested, the final version was stopped 100 times and never did damage. That still allows a true rate
of up to about 3%.

## Two things that looked safe and weren't

- **Saving progress.** A workflow engine remembers finished steps, but it can't know whether a step that never answered
  had already made its change. The system being changed has to recognise the repeat.
- **A signed approval.** The signature was genuine. But the person read one set of names and the machine acted on
  another.

## The same checks on your agent

1. **Duplicate actions:** stop it just after it changes something and before it records that. Restart it and count the
   changes.
2. **Late actions:** freeze a worker just before a change, let another finish, then wake it.
3. **Old approvals:** approve an action, change the system, then let the agent act.
4. **A fooled model:** swap in a model that does what an attacker says, and see what is still refused.
5. **Silence:** stop every worker while something waits for approval. See whether anyone is told.

Your results will differ. The method carries over to any agent that changes real systems. Run it in staging.

**Limits:** one kind of action (rollback), one kind of incident, one laptop. The crash tests use a scripted model.

**Evidence:** [full write-up, with all its limits](README.md) · [crash matrix](crash-matrix.md) ·
[every mistake and fix](what-broke.md)
