import { describe, expect, it } from 'vitest'

import {
    classifyRecoveredJobStatus,
    formatJobError,
    formatJobPhase,
    getJobLifecycleUpdate,
    getRetryCountdownSeconds,
    hasRecoveryPollingReachedLimit,
    RECOVERY_POLL_MAX_ATTEMPTS,
} from '@/utils/jobLifecycle'

describe('getJobLifecycleUpdate', () => {
    it('treats overtime as a non-terminal running state', () => {
        expect(getJobLifecycleUpdate('job.overtime')).toEqual({
            isAnalyzing: true,
            runState: 'running',
            overtimeNotice: '分析耗时较长，后台仍在继续，正在等待最终结果，请勿重复提交。',
        })
    })

    it('uses the backend overtime copy when provided', () => {
        expect(getJobLifecycleUpdate('job.overtime', { msg: '仍在生成最终报告' })?.overtimeNotice)
            .toBe('仍在生成最终报告')
    })

    it('clears an overtime notice only when a terminal event arrives', () => {
        expect(getJobLifecycleUpdate('job.completed')).toMatchObject({
            isAnalyzing: false,
            runState: 'completed',
            overtimeNotice: null,
        })
        expect(getJobLifecycleUpdate('job.failed')).toMatchObject({
            isAnalyzing: false,
            runState: 'failed',
            overtimeNotice: null,
        })
    })

    it('keeps compatibility with unrelated events from older backends', () => {
        expect(getJobLifecycleUpdate('agent.status', { status: 'in_progress' })).toBeNull()
    })
})

describe('hasRecoveryPollingReachedLimit', () => {
    it('stops recovery polling after two hours of three-second retries', () => {
        expect(hasRecoveryPollingReachedLimit(RECOVERY_POLL_MAX_ATTEMPTS - 1)).toBe(false)
        expect(hasRecoveryPollingReachedLimit(RECOVERY_POLL_MAX_ATTEMPTS)).toBe(true)
    })
})

describe('classifyRecoveredJobStatus', () => {
    it('keeps polling an old server after its false 1800-second failure', () => {
        expect(classifyRecoveredJobStatus('failed', '任务超时（超过 1800 秒），已自动终止')).toBe('running')
        expect(classifyRecoveredJobStatus('failed', 'job timeout exceeded 1800 seconds')).toBe('running')
        expect(getJobLifecycleUpdate('job.failed', {
            error: '任务超时（超过 1800 秒），已自动终止',
        })).toMatchObject({
            isAnalyzing: true,
            runState: 'running',
        })
    })

    it('still treats real backend failures as terminal', () => {
        expect(classifyRecoveredJobStatus('failed', 'GLM API authentication failed')).toBe('failed')
        expect(classifyRecoveredJobStatus('completed')).toBe('completed')
        expect(classifyRecoveredJobStatus('running')).toBe('running')
    })
})

describe('Issue #32 lifecycle events', () => {
    it('treats a cancelled recovery status as terminal instead of polling for hours', () => {
        expect(classifyRecoveredJobStatus('cancelled')).toBe('cancelled')
    })

    it('maps job.cancelled onto a terminal run state with the cancel reason', () => {
        expect(getJobLifecycleUpdate('job.cancelled', {
            error_code: 'CANCELLED',
            error_message: '用户已取消任务',
        })).toEqual({
            isAnalyzing: false,
            runState: 'cancelled',
            overtimeNotice: null,
            errorMessage: '用户已取消任务',
        })

        expect(getJobLifecycleUpdate('job.cancelled')?.errorMessage).toBe('任务已取消。')
    })

    it('keeps job.retry running and surfaces the attempt count', () => {
        expect(getJobLifecycleUpdate('job.retry', { retry_count: 2 })).toMatchObject({
            isAnalyzing: true,
            runState: 'running',
        })
        expect(getJobLifecycleUpdate('job.retry', { retry_count: 2 })?.overtimeNotice)
            .toContain('第 2 次重试')
    })

    it('announces the countdown for a scheduled retry', () => {
        const update = getJobLifecycleUpdate('job.retry_scheduled', {
            retry_count: 1,
            next_retry_at: new Date(Date.now() + 30_000).toISOString(),
        })
        expect(update).toMatchObject({ isAnalyzing: true, runState: 'running' })
        expect(update?.overtimeNotice).toMatch(/将在 \d+ 秒后自动重试/)
    })

    it('keeps a retryable failure running and waits for the automatic retry', () => {
        const update = getJobLifecycleUpdate('job.failed', {
            error_code: 'RATE_LIMITED',
            error: 'Error code: 429 too many requests',
            retryable: true,
        })
        expect(update).toMatchObject({ isAnalyzing: true, runState: 'running' })
        expect(update?.overtimeNotice).toContain('等待自动重试')

        const scheduled = getJobLifecycleUpdate('job.failed', {
            error: 'Error code: 429 too many requests',
            retryable: true,
            next_retry_at: new Date(Date.now() + 20_000).toISOString(),
        })
        expect(scheduled?.overtimeNotice).toMatch(/将在 \d+ 秒后自动重试/)
    })

    it('still terminates a non-retryable failure', () => {
        const update = getJobLifecycleUpdate('job.failed', {
            error_code: 'AUTH_INVALID',
            error: 'Missing credentials',
            retryable: false,
        })
        expect(update).toMatchObject({ isAnalyzing: false, runState: 'failed' })
        expect(update?.errorMessage).toBe('AUTH_INVALID: Missing credentials')
    })
})

describe('job lifecycle formatting', () => {
    it('combines error_code and error_message for failed jobs', () => {
        expect(formatJobError({
            error_code: 'TIMEOUT',
            error_message: '任务超时（超过 1800 秒）',
        })).toBe('TIMEOUT: 任务超时（超过 1800 秒）')
        expect(formatJobError({ error_message: '只返回消息' })).toBe('只返回消息')
        expect(formatJobError({ error: 'legacy error' })).toBe('legacy error')
        expect(formatJobError({})).toBeNull()
    })

    it('translates persisted phases and falls back to the raw value', () => {
        expect(formatJobPhase('risk_assessment')).toBe('风险评估')
        expect(formatJobPhase('custom_phase')).toBe('custom_phase')
        expect(formatJobPhase(null)).toBe('分析中')
    })

    it('computes the retry countdown from next_retry_at', () => {
        const now = Date.parse('2026-12-17T10:00:00Z')
        expect(getRetryCountdownSeconds('2026-12-17T10:00:30Z', now)).toBe(30)
        expect(getRetryCountdownSeconds('2026-12-17T09:59:00Z', now)).toBe(0)
        expect(getRetryCountdownSeconds(null, now)).toBeNull()
        expect(getRetryCountdownSeconds('not-a-date', now)).toBeNull()
    })
})
