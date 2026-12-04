"""Shadow-Eval: asynchronous, sampled quality evaluation of cheaper-model responses.

Pipeline: ``InferenceService`` offers a completed response to the ``ShadowEvalDispatcher``
(non-blocking) → sampling decision → Redis Streams queue → ``ShadowEvalWorker`` → frontier
judge → PostgreSQL → ``ThresholdController``. The user-facing request never waits on any of it.

Judge scores are an AI estimate of quality, not verified ground truth.
"""
