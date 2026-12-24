"""Whole everyday jobs, such as "clean up this spreadsheet": code carries them out, a model only reads and writes text.

Every job keeps five habits, and :mod:`openskydive.jobs.base` holds the parts for them:

1. It settles what is unclear first (:meth:`~openskydive.jobs.base.Job.choose`, :meth:`~openskydive.jobs.base.Job.ask`).
2. It keeps a way back: a backup or an undo list before any change.
3. It checks the result itself (:meth:`~openskydive.jobs.base.Job.check`), not only that a step ran.
4. It asks at the point of no return, and only there (:meth:`~openskydive.jobs.base.Job.approve`).
5. It can be started again after an interruption without doing a step twice (:class:`~openskydive.jobs.base.Journal`).

:mod:`openskydive.jobs.intent` recognises the requests and :mod:`openskydive.jobs.runner` carries them out.
"""
