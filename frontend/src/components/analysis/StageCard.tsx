import { Card, Tag, Row, Col, Empty } from 'antd'
import type { AgentStage } from '../../types'
import { FONT_SIZE } from '../../styles/typography'
import {
  formatAnalysisConfidence,
  getAnalysisSignal,
  getAnalysisStageLabel,
} from '../../utils/analysisDisplay'

interface StageCardProps {
  stage: AgentStage
  index: number
}

export function StageCard({ stage }: StageCardProps) {
  const label = getAnalysisStageLabel(stage.stage_name)
  const signal = getAnalysisSignal(stage.opinion?.signal)

  return (
    <Card
      size="small"
      title={
        <span style={{ fontWeight: 600, fontSize: FONT_SIZE.title }}>{label}</span>
      }
      extra={
        <Tag
          color={
            stage.status === 'completed'
              ? 'green'
              : stage.status === 'failed'
                ? 'red'
                : 'orange'
          }
        >
          {stage.status === 'completed'
            ? '完成'
            : stage.status === 'failed'
              ? '失败'
              : '进行中'}
        </Tag>
      }
      style={{ marginBottom: 'var(--space-md)' }}
      styles={{
        header: { padding: 'var(--space-md) var(--space-lg)' },
        body: { padding: 'var(--space-md) 32px' },
      }}
    >
      {stage.opinion ? (
        <Row gutter={16} align="top">
          <Col xs={24} sm={6} style={{ marginBottom: 12 }}>
            <Tag
              color={signal.color}
              style={{ fontSize: FONT_SIZE.meta, padding: '2px 8px' }}
            >
              {signal.label}
            </Tag>
            <div
              style={{
                fontSize: FONT_SIZE.meta,
                color: 'var(--color-text-secondary)',
                marginTop: 'var(--space-xs)',
              }}
            >
              置信度: {formatAnalysisConfidence(stage.opinion.confidence)}
            </div>
          </Col>
          <Col xs={24} sm={18}>
            <div style={{ fontSize: FONT_SIZE.body, lineHeight: 1.6 }}>
              {stage.opinion.reason || '无'}
            </div>
          </Col>
        </Row>
      ) : stage.error ? (
        <div style={{ color: 'var(--color-danger)', fontSize: FONT_SIZE.body }}>
          {stage.error}
        </div>
      ) : (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} />
      )}
    </Card>
  )
}
