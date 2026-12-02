import { formatPercent, isFiniteNumber } from './dataFormat'

const stageLabels: Record<string, string> = {
  technical_analysis: '技术分析',
  intel: '情报分析',
  risk: '风险评估',
  strategy: '策略评估',
  decision: '决策',
}

const signals = {
  buy: { label: '买入', color: 'red' },
  sell: { label: '卖出', color: 'green' },
  hold: { label: '持有', color: 'default' },
}

export function getAnalysisStageLabel(stage: string): string {
  return stageLabels[stage] || stage
}

export function getAnalysisSignal(signal: unknown) {
  return signals[signal === 'buy' || signal === 'sell' ? signal : 'hold']
}

export function formatAnalysisConfidence(value: unknown): string {
  return formatPercent(isFiniteNumber(value) ? value * 100 : null, 0)
}
