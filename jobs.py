"""리뷰 수집·판독을 백그라운드에서 돌리는 간단한 작업 관리자 (서버 프로세스 1개 기준, 메모리에 보관)."""
import secrets
import threading
import time


class JobError(Exception):
    """사용자에게 그대로 보여줄 실패 사유"""


class JobRunner:
    def __init__(self, max_parallel=2, keep_seconds=3600):
        # 작업 하나가 크롬을 최대 2개 띄우므로 동시에 돌릴 작업 수를 제한한다.
        self._slots = threading.BoundedSemaphore(max_parallel)
        self._keep = keep_seconds
        self._jobs = {}
        self._running = {}
        self._lock = threading.Lock()
        self.on_error = None  # 예상하지 못한 예외를 기록할 함수

    def start(self, key, title, fn):
        """fn(progress) → {"place_id", "message", "category", "q"}. 같은 key가 진행 중이면 그 작업 ID를 돌려준다."""
        with self._lock:
            self._expire()
            if key in self._running:
                return self._running[key]
            job_id = secrets.token_urlsafe(9)
            self._jobs[job_id] = {"id": job_id, "title": title, "state": "queued", "stage": "다른 분석이 끝나기를 기다리는 중",
                                  "created": time.time(), "finished": None, "result": None, "error": None}
            self._running[key] = job_id
        threading.Thread(target=self._run, args=(job_id, key, fn), daemon=True).start()
        return job_id

    def get(self, job_id):
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job else None

    def _update(self, job_id, **fields):
        with self._lock:
            self._jobs[job_id].update(fields)

    def _run(self, job_id, key, fn):
        try:
            with self._slots:
                self._update(job_id, state="running", stage="시작하는 중")
                result = fn(lambda stage: self._update(job_id, stage=stage))
            self._update(job_id, state="done", stage="완료", result=result)
        except JobError as exc:
            self._update(job_id, state="error", error=str(exc))
        except Exception as exc:
            if self.on_error:
                self.on_error(exc)
            self._update(job_id, state="error", error="분석 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.")
        finally:
            with self._lock:
                self._jobs[job_id]["finished"] = time.time()
                self._running.pop(key, None)

    def _expire(self):
        now = time.time()
        for job_id in [j for j, job in self._jobs.items() if job["finished"] and now - job["finished"] > self._keep]:
            del self._jobs[job_id]
