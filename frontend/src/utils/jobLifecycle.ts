export type AnalysisRunState = 'idle' | 'running' | 'completed' | 'failed' | 'cancelled'

export interface JobLifecycleUpdate {
    isAnalyzing: boolean
    runState: AnalysisRunState
    overtimeNotice: string | null
    /** 终态（失败/取消）的错误信息，供 store 展示 error_code + error_message */
    errorMessage?: string | null
}

export type RecoveredJobDisposition = 'running' | 'completed' | 'failed' | 'cancelled'

export interface JobFailureLike {
    error_code?: string | null
    error_message?: string | null
    error?: string | null
}

export const DEFAULT_OVERTIME_NOTICE = '分析耗时较长，后台仍在继续，正在等待最终结果，请勿重复提交。'
export const DEFAULT_CANCELLED_NOTICE = '任务已取消。'
export const RECOVERY_POLL_MAX_ATTEMPTS = 2 * 60 * 60 / 3
export const RECOVERY_POLL_TIMEOUT_MESSAGE = '已停止等待任务状态。后端任务可能仍在处理，请稍后到历史报告查看最终结果。'

// 后端持久化的 phase 取值 → 中文展示文案（与 api/job_state.py 的 PHASE_PROGRESS 对齐）
export const JOB_PHASE_LABELS: Record<string, string> = {
    queued: '排队中',
    initializing: '初始化',
    analysis: '多智能体分析',
    market_analysis: '市场分析',
    sentiment_analysis: '舆情分析',
    news_analysis: '新闻分析',
    fundamentals_analysis: '基本面分析',
    research_decision: '研究团队决策',
    trader_plan: '交易员计划',
    risk_assessment: '风险评估',
    final_decision: '最终决策',
    finalizing: '生成报告',
    done: '已完成',
}

export function hasRecoveryPollingReachedLimit(
    attempts: number,
    maxAttempts: number = RECOVERY_POLL_MAX_ATTEMPTS,
): boolean {
    return attempts >= maxAttempts
}

export function formatJobPhase(phase?: string | null): string {
    if (!phase) return '分析中'
    return JOB_PHASE_LABELS[phase] || phase
}

/** 失败/取消任务的可读错误文案：`错误码: 错误信息`。 */
export function formatJobError(status: JobFailureLike): string | null {
    const message = (status.error_message || status.error || '').trim()
    const code = (status.error_code || '').trim()
    if (code && message) return `${code}: ${message}`
    return code || message || null
}

/** 距离下次自动重试的剩余秒数；无法解析时返回 null。 */
export function getRetryCountdownSeconds(nextRetryAt?: string | null, nowMs: number = Date.now()): number | null {
    if (!nextRetryAt) return null
    const target = Date.parse(nextRetryAt)
    if (Number.isNaN(target)) return null
    return Math.max(0, Math.round((target - nowMs) / 1000))
}

function formatRetryAttempt(retryCount?: number): string {
    return typeof retryCount === 'number' && retryCount > 0 ? `（第 ${retryCount} 次重试）` : ''
}

export function getJobLifecycleUpdate(
    eventName: string,
    data: Record<string, unknown> = {},
): JobLifecycleUpdate | null {
    switch (eventName) {
        case 'job.running':
            return { isAnalyzing: true, runState: 'running', overtimeNotice: null }
        case 'job.overtime': {
            const suppliedMessage = data.message ?? data.msg
            return {
                isAnalyzing: true,
                runState: 'running',
                overtimeNotice: typeof suppliedMessage === 'string' && suppliedMessage.trim()
                    ? suppliedMessage
                    : DEFAULT_OVERTIME_NOTICE,
            }
        }
        case 'job.retry': {
            return {
                isAnalyzing: true,
                runState: 'running',
                overtimeNotice: `任务重试中${formatRetryAttempt(toNumber(data.retry_count))}，请稍候...`,
            }
        }
        case 'job.retry_scheduled': {
            const countdown = getRetryCountdownSeconds(
                typeof data.next_retry_at === 'string' ? data.next_retry_at : null,
            )
            const attempt = formatRetryAttempt(toNumber(data.retry_count))
            return {
                isAnalyzing: true,
                runState: 'running',
                overtimeNotice: countdown === null
                    ? `已安排自动重试${attempt}，请稍候...`
                    : `将在 ${countdown} 秒后自动重试${attempt}`,
            }
        }
        case 'job.completed':
            return { isAnalyzing: false, runState: 'completed', overtimeNotice: null }
        case 'job.cancelled':
            return {
                isAnalyzing: false,
                runState: 'cancelled',
                overtimeNotice: null,
                errorMessage:
                    asString(data.error_message) || asString(data.reason) || asString(data.message) || DEFAULT_CANCELLED_NOTICE,
            }
        case 'job.failed': {
            const errorMessage = formatJobError({
                error_code: asString(data.error_code),
                error_message: asString(data.error_message),
                error: asString(data.error),
            })
            if (
                classifyRecoveredJobStatus(
                    'failed',
                    asString(data.error_message) || asString(data.error),
                ) === 'running'
            ) {
                return {
                    isAnalyzing: true,
                    runState: 'running',
                    overtimeNotice: DEFAULT_OVERTIME_NOTICE,
                }
            }
            if (data.retryable === true) {
                // 可重试失败不是终态：后端保持 SSE 连接并自动重新排队，
                // 前端保持运行态，等待 job.retry_scheduled / job.retry。
                const countdown = getRetryCountdownSeconds(
                    typeof data.next_retry_at === 'string' ? data.next_retry_at : null,
                )
                const reason = errorMessage ? `（${errorMessage}）` : ''
                return {
                    isAnalyzing: true,
                    runState: 'running',
                    overtimeNotice: countdown === null
                        ? `任务失败${reason}，等待自动重试...`
                        : `任务失败${reason}，将在 ${countdown} 秒后自动重试`,
                }
            }
            return { isAnalyzing: false, runState: 'failed', overtimeNotice: null, errorMessage }
        }
        default:
            return null
    }
}

export function classifyRecoveredJobStatus(status: string, error?: string | null): RecoveredJobDisposition {
    if (status === 'completed') return 'completed'
    // 取消是显式终态：继续轮询只会空转两小时
    if (status === 'cancelled') return 'cancelled'
    if (status !== 'failed') return 'running'

    // Older servers marked the outer 1800-second watchdog as failed even though
    // the inner analysis continued and could still persist a completed report.
    const legacySoftTimeout = /(?:任务超时[^\n]*(?:1800|秒)|(?:timeout|timed out)[^\n]*1800)/i.test(error || '')
    return legacySoftTimeout ? 'running' : 'failed'
}

function asString(value: unknown): string | null {
    return typeof value === 'string' && value.trim() ? value : null
}

function toNumber(value: unknown): number | undefined {
    return typeof value === 'number' && Number.isFinite(value) ? value : undefined
}
