-- Open (not closed) incidents & SC tasks per team member (assigned_to = display name).
-- Timestamps: lake sys_created_on is US/Pacific wall clock → Asia/Shanghai for display.

WITH employees AS (
  SELECT EXPLODE(ARRAY(
    __EMPLOYEE_ID_LIST__
  )) AS employee_id
),
manual_names AS (
  SELECT 'HTan3' AS employee_id, 'Howie Tan' AS employee_name
  UNION ALL SELECT 'AJian3', 'Aaron Jiang'
),
sys_user_names AS (
  SELECT u.user_name AS employee_id, u.name AS employee_name
  FROM published_domain.rese_prd_servicenow.sys_user u
  WHERE u.user_name IN (__EMPLOYEE_ID_LIST_QUOTED__)
),
employee_names AS (
  SELECT e.employee_id, COALESCE(n.employee_name, e.employee_id) AS employee_name
  FROM employees e
  LEFT JOIN (
    SELECT * FROM manual_names
    UNION ALL
    SELECT * FROM sys_user_names
  ) n ON e.employee_id = n.employee_id
),
task_sla_active AS (
  SELECT TASK AS ticket_number, BUSINESS_TIME_LEFT AS business_time_left
  FROM (
    SELECT
      TASK,
      BUSINESS_TIME_LEFT,
      ROW_NUMBER() OVER (PARTITION BY TASK ORDER BY START_TIME DESC) AS rn
    FROM published_domain.rese_prd_servicenow.task_sla
    WHERE ACTIVE = true
      AND BUSINESS_TIME_LEFT IS NOT NULL
      AND TRIM(BUSINESS_TIME_LEFT) <> ''
  ) ranked
  WHERE rn = 1
),
open_incidents AS (
  SELECT
    n.employee_id,
    n.employee_name,
    i.number AS ticket_number,
    'incident' AS ticket_type,
    i.state,
    date_format(
      from_utc_timestamp(
        to_utc_timestamp(cast(i.sys_created_on AS TIMESTAMP), 'America/Los_Angeles'),
        'Asia/Shanghai'
      ),
      'yyyy-MM-dd HH:mm'
    ) AS created_at,
    i.short_description,
    CAST(NULL AS STRING) AS business_time_left
  FROM published_domain.rese_prd_servicenow.incident i
  INNER JOIN employee_names n ON i.assigned_to = n.employee_name
  WHERE i.state NOT IN ('Resolved', 'Closed', 'Canceled', 'Cancelled')
),
open_tasks AS (
  SELECT
    n.employee_id,
    n.employee_name,
    t.number AS ticket_number,
    'task' AS ticket_type,
    t.state,
    date_format(
      from_utc_timestamp(
        to_utc_timestamp(cast(t.sys_created_on AS TIMESTAMP), 'America/Los_Angeles'),
        'Asia/Shanghai'
      ),
      'yyyy-MM-dd HH:mm'
    ) AS created_at,
    t.short_description,
    sla.business_time_left
  FROM published_domain.rese_prd_servicenow.sc_task t
  INNER JOIN employee_names n ON t.assigned_to = n.employee_name
  LEFT JOIN task_sla_active sla ON sla.ticket_number = t.number
  WHERE t.state NOT IN (
    'Resolved', 'Closed', 'Closed Complete', 'Closed Incomplete', 'Canceled', 'Cancelled'
  )
)
SELECT employee_id, employee_name, ticket_number, ticket_type, state, created_at, short_description, business_time_left
FROM open_incidents
UNION ALL
SELECT employee_id, employee_name, ticket_number, ticket_type, state, created_at, short_description, business_time_left
FROM open_tasks
ORDER BY employee_name, ticket_type, created_at DESC, ticket_number