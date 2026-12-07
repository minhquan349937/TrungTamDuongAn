-- Keep the exact suggestions for each VB child goal, including source order.
-- Activities with the same name may be reused by several children of a goal.
SET NAMES utf8mb4;
CREATE TABLE IF NOT EXISTS suggested_activity_specific_goals (
    activity_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    specific_goal_id VARCHAR(8) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    display_order INT NOT NULL DEFAULT 0,
    PRIMARY KEY (activity_id, specific_goal_id),
    KEY ix_activity_specific_goal_order (specific_goal_id, display_order, activity_id),
    CONSTRAINT fk_activity_specific_activity FOREIGN KEY (activity_id)
        REFERENCES suggested_activities(id) ON DELETE RESTRICT,
    CONSTRAINT fk_activity_specific_goal FOREIGN KEY (specific_goal_id)
        REFERENCES specific_goals(id) ON DELETE RESTRICT,
    CONSTRAINT ck_activity_specific_order CHECK (display_order >= 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;
