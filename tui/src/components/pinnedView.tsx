import { Box } from "@k3code/ink";
import { useStore } from "@nanostores/react";

import { type GoalLine, useGoalLine } from "../app/goalStatus.js";
import { toggleTodoCollapsed, useTurnSelector } from "../app/turnStore.js";
import { $uiState } from "../app/uiStore.js";
import type { Theme } from "../theme.js";
import type { TodoItem } from "../types.js";

import { GoalBarView } from "./goalBar.js";
import { TodoPanel } from "./todoPanel.js";

/** The pinned block above the status rule: goal line, then the live To-Do. Null when collapsed or empty. */
export function PinnedViewBody({
  collapsed,
  cols,
  goal,
  maxRows,
  onToggleTodo,
  t,
  todoCollapsed,
  todos,
}: {
  collapsed: boolean;
  cols: number;
  goal: GoalLine | null;
  maxRows: number;
  onToggleTodo?: () => void;
  t: Theme;
  todoCollapsed?: boolean;
  todos: TodoItem[];
}) {
  if (collapsed || (!goal && !todos.length)) {
    return null;
  }

  return (
    <Box flexDirection="column">
      {goal && <GoalBarView cols={cols} line={goal} t={t} />}
      {todos.length > 0 && (
        <TodoPanel
          collapsed={todoCollapsed}
          maxRows={maxRows}
          onToggle={onToggleTodo}
          pinned
          t={t}
          todos={todos}
        />
      )}
    </Box>
  );
}

export function PinnedView({ cols }: { cols: number }) {
  const ui = useStore($uiState);
  const goal = useGoalLine();
  const todos = useTurnSelector((state) => state.todos);
  const todoCollapsed = useTurnSelector((state) => state.todoCollapsed);

  return (
    <PinnedViewBody
      collapsed={ui.viewCollapsed}
      cols={cols}
      goal={ui.viewGoal ? goal : null}
      maxRows={ui.viewTodoRows}
      onToggleTodo={toggleTodoCollapsed}
      t={ui.theme}
      todoCollapsed={todoCollapsed}
      todos={ui.viewTodo && ui.viewTodoPin ? todos : []}
    />
  );
}
