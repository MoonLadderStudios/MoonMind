import {
  WORKFLOW_STATUS_TRACEABILITY,
  workflowStatusPillProps,
} from '../status/workflowStatus';

export const EXECUTING_STATUS_PILL_TRACEABILITY = WORKFLOW_STATUS_TRACEABILITY;

export type {
  WorkflowStatusPillOptions as ExecutionStatusPillOptions,
  WorkflowStatusPillProps as ExecutionStatusPillProps,
} from '../status/workflowStatus';

export { workflowStatusPillProps as executionStatusPillProps };

