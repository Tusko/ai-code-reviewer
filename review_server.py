import logging
from dataclasses import replace

from flask import Flask, jsonify, request

from reviewer import config, gitlab_client
from reviewer.events import (  # noqa: F401  re-exported for tests and callers
    REVIEW_RE, STOP_RE, ReviewJob, should_review, strip_quotes,
)
from reviewer.pipeline import mute_merge_request, review_merge_request
from reviewer.queue import start_worker

config.configure_logging()

app = Flask(__name__)

_review_llm = f"openrouter:{config.OPENROUTER_REVIEW_MODEL}"
if config.OPENROUTER_REVIEW_FALLBACK_MODELS:
    _review_llm += " -> " + " -> ".join(config.OPENROUTER_REVIEW_FALLBACK_MODELS)
if not config.OPENROUTER_API_KEY:
    _review_llm += "  [NO API KEY — every file will error]"
logging.info(
    "Review LLM: %s ctx=%s max_out=%s per_file_timeout=%ss mr_timeout=%ss "
    "concurrency=%s include_context=%s",
    _review_llm, config.REVIEW_CONTEXT_TOKENS, config.REVIEW_MAX_OUTPUT_TOKENS,
    config.PER_FILE_TIMEOUT_S, config.MR_TIMEOUT_S, config.REVIEW_CONCURRENCY,
    config.INCLUDE_FILE_CONTEXT,
)
if config.SIDOROVICH_OLLAMA_FALLBACK:
    logging.info(
        "Ollama voice fallback: host=%s model=%s num_ctx=%s num_predict=%s "
        "num_batch=%s", config.OLLAMA_HOST, config.OLLAMA_MODEL,
        config.OLLAMA_NUM_CTX, config.OLLAMA_NUM_PREDICT, config.OLLAMA_NUM_BATCH,
    )
if config.OPENROUTER_API_KEY:
    _sidorovich_llm = f"openrouter:{config.OPENROUTER_MODEL}"
    if config.OPENROUTER_FALLBACK_MODELS:
        _sidorovich_llm += " -> " + " -> ".join(config.OPENROUTER_FALLBACK_MODELS)
elif config.SIDOROVICH_OLLAMA_FALLBACK:
    _sidorovich_llm = f"ollama:{config.OLLAMA_MODEL} (fallback)"
else:
    _sidorovich_llm = "disabled (no OPENROUTER_API_KEY)"
logging.info("Sidorovich LLM: %s", _sidorovich_llm)
logging.info(
    "Guardrails: enabled=%s max_mr_files=%s comment_budget=%s ledger_max_hunks=%s",
    config.SIDOROVICH_ENABLED, config.MAX_MR_FILES,
    config.MR_COMMENT_BUDGET, config.LEDGER_MAX_HUNKS,
)


def queue_key(job: ReviewJob) -> str:
    """Coalescing key. The command is part of it so a queued mute is never
    replaced by a review for the same merge request."""
    return f"{job.project_id}:{job.mr_iid}:{job.command}"


def _handle(job: ReviewJob) -> None:
    if job.command == "mute":
        mute_merge_request(job.project_id, job.mr_iid)
        return
    review_merge_request(job.project_id, job.mr_iid, force=job.force)


review_queue = start_worker(_handle)


@app.route("/webhook", methods=["POST"])
def webhook():
    token = request.headers.get("X-Gitlab-Token")
    if config.WEBHOOK_SECRET and token != config.WEBHOOK_SECRET:
        return jsonify({"error": "Invalid token"}), 403

    job = should_review(request.headers.get("X-Gitlab-Event"), request.json or {})
    if not job:
        return jsonify({"message": "Ignored event"}), 200

    if job.command == "mute":
        if review_queue.drop(f"{job.project_id}:{job.mr_iid}:review"):
            logging.info("Dropped the queued review for MR !%s in favour of the "
                         "mute", job.mr_iid)
    else:
        queued = review_queue.peek(queue_key(job))
        if getattr(queued, "force", False) and not job.force:
            # Coalescing keeps the newer payload, so a push landing behind a
            # human's /review would otherwise silently downgrade it and the
            # ledger would then suppress everything.
            job = replace(job, force=True)

    if review_queue.submit(queue_key(job), job):
        return jsonify({"message": "Review queued", "depth": review_queue.size()}), 202
    return jsonify({"error": "Review queue full"}), 503


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "queue_depth": review_queue.size()}), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
