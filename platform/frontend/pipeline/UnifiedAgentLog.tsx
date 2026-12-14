// SPDX-License-Identifier: MPL-2.0
import React, { useState, useRef, useEffect } from 'react';
import { motion, AnimatePresence } from 'framer-motion';
import { ValidationStepLog } from '../types';
import { ChevronDown, ChevronUp, Terminal, Filter } from 'lucide-react';

export interface UnifiedAgentLogProps {
  logs: ValidationStepLog[];
  isExpanded?: boolean;
  onToggleExpand?: (expanded: boolean) => void;
}

const severityColors: Record<string, string> = {
  success: 'text-emerald-400',
  error: 'text-red-400',
  running: 'text-blue-400',
  retrying: 'text-amber-400',
  info: 'text-gray-300'
};

const UnifiedAgentLog: React.FC<UnifiedAgentLogProps> = ({
  logs: incomingLogs,
  isExpanded = true,
  onToggleExpand,
}) => {
  // Defensive: PipelineDetailView maps a store slice that can hydrate as undefined
  // (HUMAN_REVIEW session with no streamed log batch) — never filter/map a missing list.
  const logs = (Array.isArray(incomingLogs) ? incomingLogs : []).filter(
    (entry): entry is NonNullable<typeof entry> => Boolean(entry) && typeof entry === 'object'
  );
  const [internalExpanded, setInternalExpanded] = useState(isExpanded);
  const [severityFilter, setSeverityFilter] = useState<string>('all');
  const [agentFilter, setAgentFilter] = useState<string>('all');
  const scrollRef = useRef<HTMLDivElement>(null);

  const expanded = onToggleExpand ? isExpanded : internalExpanded;

  useEffect(() => {
    if (!onToggleExpand) {
      setInternalExpanded(isExpanded);
    }
  }, [isExpanded, onToggleExpand]);

  const handleToggle = () => {
    if (onToggleExpand) {
      onToggleExpand(!expanded);
    } else {
      setInternalExpanded(!expanded);
    }
  };

  useEffect(() => {
    if (expanded && scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [logs, expanded]);

  const uniqueAgents = Array.from(new Set(logs.map(l => l.stage))).filter(Boolean);

  const filteredLogs = logs.filter(log => {
    if (severityFilter !== 'all' && log.status !== severityFilter && !(severityFilter === 'info' && !['success', 'error', 'running', 'retrying'].includes(log.status))) {
      return false;
    }
    if (agentFilter !== 'all' && log.stage !== agentFilter) {
      return false;
    }
    return true;
  });

  return (
    <div className="w-full bg-slate-900 border border-slate-700/50 rounded-xl overflow-hidden shadow-lg flex flex-col font-mono text-[12px] leading-relaxed">
      {/* Header Toolbar — the collapse trigger is a real <button> with exposed
          state; the filter selects live OUTSIDE it (invalid nesting otherwise). */}
      <div className="bg-slate-800/80 border-b border-slate-700/50 flex items-center">
        <button
          type="button"
          aria-expanded={expanded}
          aria-controls="agent-log-body"
          onClick={handleToggle}
          className="flex-1 min-w-0 h-10 px-4 flex items-center space-x-3 cursor-pointer select-none text-left"
        >
          <Terminal size={14} className="text-slate-400 shrink-0" />
          <span className="font-semibold text-slate-200 tracking-wide truncate">Agent Reasoning Stream</span>
          <span className="text-slate-500 shrink-0">
            ({logs.length} events)
          </span>
        </button>

        <div className="flex items-center space-x-4 pr-4 shrink-0" onClick={(e) => e.stopPropagation()}>
          {expanded && (
            <>
              <div className="flex items-center space-x-2">
                <Filter size={12} className="text-slate-400" />
                <select
                  value={severityFilter}
                  onChange={(e) => setSeverityFilter(e.target.value)}
                  aria-label="Filter logs by severity"
                  title="Filter logs by severity"
                  className="bg-slate-900 border border-slate-700 text-slate-300 text-[11px] rounded px-2 py-0.5 outline-none focus:border-orange-500 transition-colors"
                >
                  <option value="all">All Severities</option>
                  <option value="success">Success</option>
                  <option value="error">Error</option>
                  <option value="running">Running</option>
                  <option value="info">Info</option>
                </select>
              </div>
              <div className="flex items-center space-x-2">
                <select
                  value={agentFilter}
                  onChange={(e) => setAgentFilter(e.target.value)}
                  aria-label="Filter logs by agent"
                  title="Filter logs by agent"
                  className="bg-slate-900 border border-slate-700 text-slate-300 text-[11px] rounded px-2 py-0.5 outline-none focus:border-orange-500 transition-colors"
                >
                  <option value="all">All Agents</option>
                  {uniqueAgents.map(agent => (
                    <option key={agent} value={agent}>{agent}</option>
                  ))}
                </select>
              </div>
            </>
          )}
          <span className="text-slate-400" aria-hidden="true">
            {expanded ? <ChevronUp size={16} /> : <ChevronDown size={16} />}
          </span>
        </div>
      </div>

      {/* Log Body */}
      <AnimatePresence initial={false}>
        {expanded && (
          <motion.div
            initial={{ height: 0 }}
            animate={{ height: 300 }}
            exit={{ height: 0 }}
            transition={{ type: 'spring', stiffness: 300, damping: 30 }}
            id="agent-log-body"
            className="w-full bg-slate-900"
          >
            <div 
              ref={scrollRef}
              className="p-4 h-full overflow-y-auto space-y-2"
            >
              {filteredLogs.length === 0 ? (
                <div className="text-slate-500 italic text-center mt-4">No logs found matching filters.</div>
              ) : (
                filteredLogs.map((log, i) => (
                  <div key={i} className="flex items-start space-x-3 font-mono">
                    <span className="text-slate-500 shrink-0 select-none">
                      [{new Date(log.timestamp).toLocaleTimeString([], { hour12: false })}]
                    </span>
                    {log.stage && (
                      <span className="text-[#94a3b8] shrink-0 font-semibold select-none">
                        [{log.stage}]
                      </span>
                    )}
                    <span className={`${severityColors[log.status] || severityColors.info} whitespace-pre-wrap break-words`}>
                      {log.message}
                    </span>
                  </div>
                ))
              )}
            </div>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
};

export default UnifiedAgentLog;
