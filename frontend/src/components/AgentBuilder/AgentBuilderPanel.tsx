import React, { useState, useEffect, useRef } from 'react';
import {
  Play,
  Save,
  Plus,
  Code,
  History,
  Check,
  Cpu,
} from 'lucide-react';
import {
  WorkflowDefinition,
  WorkflowNode,
  WorkflowEdge,
  WorkflowNodeType,
  isOptionalToolType,
} from '../../types/workflow';
import { DocumentItem } from '../../types';
import { ToolPaletteRibbon } from './ToolPaletteRibbon';
import { WorkflowCanvas } from './WorkflowCanvas';
import { WorkflowNodeDrawer } from './WorkflowNodeDrawer';
import { MermaidCodeModal, generateMermaidCode } from './MermaidCodeModal';
import { createWorkflowApi, updateWorkflowApi, logCanvasCodeApi, streamChat } from '../../services/api';

interface AgentBuilderPanelProps {
  workflow?: WorkflowDefinition | null;
  onSaveWorkflow?: (workflow: WorkflowDefinition) => Promise<WorkflowDefinition>;
  onExecuteInChat?: (prompt: string, workflow: WorkflowDefinition) => void;
  onOpenHistory?: () => void;
  onNewWorkflow?: () => void;
  documents?: DocumentItem[];
  onUploadDocument?: (file: File) => Promise<DocumentItem | null>;
}

function createDefaultWorkflow(): WorkflowDefinition {
  const id = `wf_${Date.now()}`;
  const inputNode: WorkflowNode = {
    id: 'node_input',
    type: 'input',
    title: 'User Query',
    category: 'all',
    icon: 'MessageSquare',
    x: 60,
    y: 160,
    config: {
      default_query: 'Get me the list of recently funded companies in the AI domain',
    },
    status: 'idle',
  };

  const agentNode: WorkflowNode = {
    id: 'node_agent',
    type: 'agent',
    title: 'AutoFlow Decision Agent',
    category: 'all',
    icon: 'Cpu',
    x: 340,
    y: 145,
    config: {
      system_prompt_prefix: '',
      attached_tools: ['web_search'],
      tool_configs: {},
    },
    status: 'idle',
  };

  const viewerNode: WorkflowNode = {
    id: 'node_viewer',
    type: 'viewer',
    title: 'Browse / Result Viewer',
    category: 'export',
    icon: 'Eye',
    x: 670,
    y: 160,
    config: {
      viewer_title: 'Synthesized Result View',
    },
    status: 'idle',
  };

  const edges: WorkflowEdge[] = [
    {
      id: 'edge_in_agent',
      fromNodeId: 'node_input',
      toNodeId: 'node_agent',
      edgeType: 'flow',
    },
    {
      id: 'edge_agent_out',
      fromNodeId: 'node_agent',
      toNodeId: 'node_viewer',
      edgeType: 'flow',
    },
  ];

  return {
    id,
    name: 'Custom Agent Pipeline',
    description: 'Visual multi-tool workflow powered by AutoFlow Agent & Completeness Validator',
    system_prompt_prefix: '',
    nodes: [inputNode, agentNode, viewerNode],
    edges,
    mermaid_code: generateMermaidCode('Custom Agent Pipeline', [inputNode, agentNode, viewerNode], edges),
  };
}

function mapNodeTypeToBackendTool(type: WorkflowNodeType): string | null {
  switch (type) {
    case 'rag': return 'retrieve_document_context';
    case 'web_search': return 'web_search';
    case 'web_scrape': return 'web_scrape';
    case 'calculate': return 'calculate';
    case 'time': return 'get_current_time';
    case 'vision': return 'process_image';
    case 'export_pdf': return 'export_chat_pdf';
    case 'export_docx': return 'export_chat_docx';
    case 'export_excel': return 'export_chat_excel';
    case 'export_txt': return 'export_chat_txt';
    default: return null;
  }
}

export function extractWorkflowExecutionSettings(workflow: WorkflowDefinition, overridePrompt?: string) {
  const inputNode = workflow.nodes.find((n) => n.type === 'input');
  const agentNode = workflow.nodes.find((n) => n.type === 'agent');
  const ragNodes = workflow.nodes.filter((n) => n.type === 'rag');
  const scrapeNodes = workflow.nodes.filter((n) => n.type === 'web_scrape');

  const prompt = (overridePrompt || '').trim() || (inputNode?.config?.default_query || '').trim();
  const systemPromptPrefix =
    agentNode?.config?.system_prompt_prefix || workflow.system_prompt_prefix || '';

  const attachedTools: WorkflowNodeType[] = agentNode?.config?.attached_tools || [];
  const toolConfigs = agentNode?.config?.tool_configs || {};

  const allFileIds = Array.from(
    new Set([
      ...ragNodes.flatMap((n) => n.config?.selected_file_ids || []),
      ...(toolConfigs.rag?.selected_file_ids || []),
    ])
  );

  const allUrls = Array.from(
    new Set([
      ...scrapeNodes.flatMap((n) => n.config?.urls || []),
      ...(toolConfigs.web_scrape?.urls || []),
    ])
  );

  const enabledToolSet = new Set<string>(['calculate', 'get_current_time']);
  workflow.nodes.forEach((n) => {
    const mapped = mapNodeTypeToBackendTool(n.type);
    if (mapped) enabledToolSet.add(mapped);
  });
  attachedTools.forEach((tType) => {
    const mapped = mapNodeTypeToBackendTool(tType);
    if (mapped) enabledToolSet.add(mapped);
  });
  if (allFileIds.length > 0) enabledToolSet.add('retrieve_document_context');
  if (allUrls.length > 0) enabledToolSet.add('web_scrape');

  return {
    prompt,
    systemPromptPrefix,
    allFileIds,
    allUrls,
    enabledTools: Array.from(enabledToolSet),
  };
}

export const AgentBuilderPanel: React.FC<AgentBuilderPanelProps> = ({
  workflow: initialWorkflow,
  onSaveWorkflow,
  onExecuteInChat,
  onOpenHistory,
  onNewWorkflow,
  documents = [],
  onUploadDocument,
}) => {
  const [currentWorkflow, setCurrentWorkflow] = useState<WorkflowDefinition>(() => {
    return initialWorkflow || createDefaultWorkflow();
  });

  const loadedWorkflowIdRef = useRef<string | null>(initialWorkflow?.id || null);

  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [focusedAttachedTool, setFocusedAttachedTool] = useState<WorkflowNodeType | null>(null);
  const [isMermaidOpen, setIsMermaidOpen] = useState(false);
  const [isSaving, setIsSaving] = useState(false);
  const [saveSuccess, setSaveSuccess] = useState(false);

  const [executionState, setExecutionState] = useState<{
    isRunning: boolean;
    streamOutput: string;
    activeStep: string | null;
    completed: boolean;
    error: string | null;
    prompt: string;
  }>(() => {
    const init = initialWorkflow || createDefaultWorkflow();
    const inputNode = init.nodes.find((n) => n.type === 'input');
    return {
      isRunning: false,
      streamOutput: '',
      activeStep: null,
      completed: false,
      error: null,
      prompt: inputNode?.config?.default_query || '',
    };
  });

  // Automatically sync generated Mermaid code to coding terminal whenever tools or edges change
  useEffect(() => {
    const timer = setTimeout(() => {
      const mermaidString = generateMermaidCode(
        currentWorkflow.name,
        currentWorkflow.nodes,
        currentWorkflow.edges
      );
      logCanvasCodeApi({
        workflow_name: currentWorkflow.name,
        node_count: currentWorkflow.nodes.length,
        edge_count: currentWorkflow.edges.length,
        mermaid_code: mermaidString,
      }).catch(() => {});
    }, 400);
    return () => clearTimeout(timer);
  }, [currentWorkflow.name, currentWorkflow.nodes, currentWorkflow.edges]);

  // Only reset workspace & execution state when switching to a DIFFERENT workflow ID (never on self-save!)
  useEffect(() => {
    const incomingId = initialWorkflow?.id || null;
    if (incomingId && incomingId === loadedWorkflowIdRef.current) {
      return;
    }

    if (initialWorkflow) {
      loadedWorkflowIdRef.current = initialWorkflow.id;
      setCurrentWorkflow(initialWorkflow);
      const inputNode = initialWorkflow.nodes.find((n) => n.type === 'input');
      setExecutionState({
        isRunning: false,
        streamOutput: '',
        activeStep: null,
        completed: false,
        error: null,
        prompt: inputNode?.config?.default_query || '',
      });
      setSelectedNodeId(null);
      setFocusedAttachedTool(null);
    } else if (loadedWorkflowIdRef.current !== null) {
      loadedWorkflowIdRef.current = null;
      const freshWf = createDefaultWorkflow();
      setCurrentWorkflow(freshWf);
      setSelectedNodeId(null);
      setFocusedAttachedTool(null);
      setExecutionState({
        isRunning: false,
        streamOutput: '',
        activeStep: null,
        completed: false,
        error: null,
        prompt: freshWf.nodes.find((n) => n.type === 'input')?.config?.default_query || '',
      });
    }
  }, [initialWorkflow]);

  const setNodeStatus = (nodeTypeFilter: (n: WorkflowNode) => boolean, status: WorkflowNode['status']) => {
    setCurrentWorkflow((prev) => ({
      ...prev,
      nodes: prev.nodes.map((n) => (nodeTypeFilter(n) ? { ...n, status } : n)),
    }));
  };

  // Execute pipeline from on-screen output node drawer or top bar button
  const handleRunExecution = async () => {
    if (executionState.isRunning) return;

    const { prompt, systemPromptPrefix, allFileIds, allUrls, enabledTools } =
      extractWorkflowExecutionSettings(currentWorkflow, executionState.prompt);

    const agentNode = currentWorkflow.nodes.find((n) => n.type === 'agent');
    const outputNode =
      currentWorkflow.nodes.find((n) => n.type === 'viewer') ||
      currentWorkflow.nodes.find((n) => n.type.startsWith('export_')) ||
      agentNode ||
      null;

    if (outputNode && selectedNodeId !== outputNode.id) {
      setSelectedNodeId(outputNode.id);
      setFocusedAttachedTool(null);
    }

    if (!prompt) {
      setExecutionState((prev) => ({
        ...prev,
        error: 'Please enter a User Query / Runtime Prompt before running the workflow.',
        activeStep: 'Missing input prompt',
      }));
      return;
    }

    // Save quietly before streaming (and ensure loadedWorkflowIdRef matches so useEffect won't wipe stream)
    loadedWorkflowIdRef.current = currentWorkflow.id;
    await handleSave();

    const effectivePrompt =
      allUrls.length > 0
        ? `${prompt}\n\n[Target URLs provided in workflow for web_scrape: ${allUrls.join(', ')}]`
        : prompt;

    setExecutionState((prev) => ({
      ...prev,
      prompt,
      isRunning: true,
      streamOutput: '',
      error: null,
      activeStep: 'Initializing agent graph & validator...',
      completed: false,
    }));

    setNodeStatus(() => true, 'idle');
    setNodeStatus((n) => n.type === 'input', 'completed');
    setNodeStatus((n) => n.type === 'agent', 'running');

    const threadId = `wf_run_${Date.now()}`;
    let streamErrored = false;

    try {
      await streamChat(
        effectivePrompt,
        [],
        threadId,
        {
          onToken: (token) => {
            setExecutionState((prev) => ({ ...prev, streamOutput: prev.streamOutput + token }));
          },
          onNodeStart: (node, label) => {
            if (node === 'agent') setNodeStatus((n) => n.type === 'agent', 'running');
            setExecutionState((prev) => ({ ...prev, activeStep: `Running node: ${label || node}` }));
          },
          onNodeEnd: (node) => {
            if (node === 'validator') {
              setExecutionState((prev) => ({
                ...prev,
                activeStep: 'Completeness Validator: Verified (>=80% evidence)',
              }));
            }
          },
          onToolStart: (toolName) => {
            setNodeStatus((n) => mapNodeTypeToBackendTool(n.type) === toolName, 'running');
            setExecutionState((prev) => ({ ...prev, activeStep: `Executing tool: ${toolName}...` }));
          },
          onToolEnd: (toolName) => {
            setNodeStatus((n) => mapNodeTypeToBackendTool(n.type) === toolName, 'completed');
            setExecutionState((prev) => ({ ...prev, activeStep: `Completed tool: ${toolName}` }));
          },
          onEvent: () => {},
          onDone: (finalContent) => {
            if (finalContent) {
              setExecutionState((prev) => ({ ...prev, streamOutput: finalContent }));
            }
          },
          onError: (err) => {
            streamErrored = true;
            console.error('Workflow execution error:', err);
            setNodeStatus((n) => n.type === 'agent', 'error');
            setExecutionState((prev) => ({
              ...prev,
              error: String(err),
              activeStep: `Execution failed`,
            }));
          },
        },
        undefined,
        undefined,
        undefined,
        enabledTools,
        allFileIds,
        systemPromptPrefix
      );

      if (!streamErrored) {
        setNodeStatus((n) => n.type === 'agent' || n.type === 'viewer' || n.type.startsWith('export_'), 'completed');
        setExecutionState((prev) => ({
          ...prev,
          completed: true,
          activeStep: 'Execution completed successfully!',
        }));
        if (outputNode) {
          handleUpdateConfig(outputNode.id, { ...outputNode.config, has_output: true });
        }
      }
    } catch (err: any) {
      console.error('Execution stream failed:', err);
      setNodeStatus((n) => n.type === 'agent', 'error');
      setExecutionState((prev) => ({
        ...prev,
        error: err?.message || 'Server error while running workflow',
        activeStep: 'Execution failed',
      }));
    } finally {
      setExecutionState((prev) => ({ ...prev, isRunning: false }));
    }
  };

  // Handle runtime prompt change, keeping input node config synchronized
  const handlePromptChange = (prompt: string) => {
    setExecutionState((prev) => ({ ...prev, prompt, error: null }));
    setCurrentWorkflow((prev) => ({
      ...prev,
      nodes: prev.nodes.map((n) =>
        n.type === 'input'
          ? { ...n, config: { ...n.config, default_query: prompt } }
          : n
      ),
    }));
  };

  const selectedNode = currentWorkflow.nodes.find((n) => n.id === selectedNodeId) || null;

  // Add node from ribbon
  const handleAddNode = (type: WorkflowNodeType, x?: number, y?: number) => {
    const newId = `node_${type}_${Date.now().toString(36)}`;
    let title = 'Tool Node';

    switch (type) {
      case 'input': title = 'User Query'; break;
      case 'rag': title = 'Document Scope (RAG)'; break;
      case 'web_scrape': title = 'Web Scraper (Firecrawl)'; break;
      case 'web_search': title = 'Web Search (Tavily)'; break;
      case 'calculate': title = 'Math Calculator'; break;
      case 'time': title = 'Date & Timezones'; break;
      case 'vision': title = 'Multimodal Vision'; break;
      case 'agent': title = 'AutoFlow Decision Agent'; break;
      case 'viewer': title = 'Browse / Result Viewer'; break;
      case 'export_docx': title = 'Word Document (.docx)'; break;
      case 'export_pdf': title = 'PDF Report (.pdf)'; break;
      case 'export_excel': title = 'Excel Sheet (.xlsx)'; break;
      case 'export_txt': title = 'Plain Text (.txt)'; break;
    }

    const posX = x ?? 260 + Math.random() * 80;
    const posY = y ?? 140 + Math.random() * 80;

    const initialConfig: Record<string, any> =
      type === 'agent'
        ? { system_prompt_prefix: '', attached_tools: [], tool_configs: {} }
        : {};

    const newNode: WorkflowNode = {
      id: newId,
      type,
      title,
      category: 'all',
      icon: 'Tool',
      x: posX,
      y: posY,
      config: initialConfig,
      status: 'idle',
    };

    setCurrentWorkflow((prev) => ({
      ...prev,
      nodes: [...prev.nodes, newNode],
    }));

    setSelectedNodeId(newId);
    setFocusedAttachedTool(null);
  };

  // Attach / Detach tools inside an LLM Agent node's Tool Box
  const handleAttachToolToAgent = (agentNodeId: string, toolType: WorkflowNodeType) => {
    if (!isOptionalToolType(toolType)) return;
    setCurrentWorkflow((prev) => ({
      ...prev,
      nodes: prev.nodes.map((n) => {
        if (n.id !== agentNodeId) return n;
        const existing: WorkflowNodeType[] = n.config?.attached_tools || [];
        if (existing.includes(toolType)) return n;
        return {
          ...n,
          config: {
            ...n.config,
            attached_tools: [...existing, toolType],
          },
        };
      }),
    }));
    setSelectedNodeId(agentNodeId);
    setFocusedAttachedTool(toolType);
  };

  const handleDetachToolFromAgent = (agentNodeId: string, toolType: WorkflowNodeType) => {
    setCurrentWorkflow((prev) => ({
      ...prev,
      nodes: prev.nodes.map((n) => {
        if (n.id !== agentNodeId) return n;
        const existing: WorkflowNodeType[] = n.config?.attached_tools || [];
        return {
          ...n,
          config: {
            ...n.config,
            attached_tools: existing.filter((t) => t !== toolType),
          },
        };
      }),
    }));
    if (focusedAttachedTool === toolType) {
      setFocusedAttachedTool(null);
    }
  };

  const handleSelectAttachedTool = (agentNodeId: string, toolType: WorkflowNodeType) => {
    setSelectedNodeId(agentNodeId);
    setFocusedAttachedTool(toolType);
  };

  const handleUpdateNodes = (newNodes: WorkflowNode[]) => {
    setCurrentWorkflow((prev) => ({
      ...prev,
      nodes: newNodes,
    }));
  };

  const handleUpdateEdges = (newEdges: WorkflowEdge[]) => {
    setCurrentWorkflow((prev) => ({
      ...prev,
      edges: newEdges,
    }));
  };

  const handleDeleteNode = (nodeId: string) => {
    setCurrentWorkflow((prev) => ({
      ...prev,
      nodes: prev.nodes.filter((n) => n.id !== nodeId),
      edges: prev.edges.filter((e) => e.fromNodeId !== nodeId && e.toNodeId !== nodeId),
    }));
    if (selectedNodeId === nodeId) {
      setSelectedNodeId(null);
      setFocusedAttachedTool(null);
    }
  };

  const handleDeleteEdge = (edgeId: string) => {
    setCurrentWorkflow((prev) => ({
      ...prev,
      edges: prev.edges.filter((e) => e.id !== edgeId),
    }));
  };

  const handleUpdateConfig = (nodeId: string, updatedConfig: Record<string, any>) => {
    const targetNode = currentWorkflow.nodes.find((n) => n.id === nodeId);
    if (targetNode?.type === 'input' && updatedConfig.default_query !== undefined) {
      setExecutionState((prev) => ({ ...prev, prompt: updatedConfig.default_query, error: null }));
    }

    setCurrentWorkflow((prev) => {
      const target = prev.nodes.find((n) => n.id === nodeId);
      const isAgent = target?.type === 'agent';
      return {
        ...prev,
        system_prompt_prefix:
          isAgent && updatedConfig.system_prompt_prefix !== undefined
            ? updatedConfig.system_prompt_prefix
            : prev.system_prompt_prefix,
        nodes: prev.nodes.map((n) => (n.id === nodeId ? { ...n, config: updatedConfig } : n)),
      };
    });
  };

  const handleUpdateTitle = (nodeId: string, newTitle: string) => {
    setCurrentWorkflow((prev) => ({
      ...prev,
      nodes: prev.nodes.map((n) => (n.id === nodeId ? { ...n, title: newTitle } : n)),
    }));
  };

  const handleSave = async (overrideWorkflow?: WorkflowDefinition) => {
    setIsSaving(true);
    setSaveSuccess(false);

    const baseWorkflow = overrideWorkflow || currentWorkflow;

    const updatedNodes = baseWorkflow.nodes.map((n) => {
      if (n.type === 'input') {
        const syncedQuery = executionState.prompt.trim()
          ? executionState.prompt
          : n.config?.default_query || '';
        return {
          ...n,
          config: {
            ...n.config,
            default_query: syncedQuery,
          },
        };
      }
      return n;
    });

    const agentNode = updatedNodes.find((n) => n.type === 'agent');
    const systemPrefix =
      agentNode?.config?.system_prompt_prefix || baseWorkflow.system_prompt_prefix || '';

    const mermaid = generateMermaidCode(
      baseWorkflow.name,
      updatedNodes,
      baseWorkflow.edges
    );

    const payload: WorkflowDefinition = {
      ...baseWorkflow,
      system_prompt_prefix: systemPrefix,
      nodes: updatedNodes,
      mermaid_code: mermaid,
    };

    try {
      if (onSaveWorkflow) {
        const saved = await onSaveWorkflow(payload);
        loadedWorkflowIdRef.current = saved.id;
        setCurrentWorkflow((prev) => ({
          ...saved,
          // Preserve live runtime node statuses if currently running
          nodes: saved.nodes.map((sn) => {
            const localMatch = prev.nodes.find((ln) => ln.id === sn.id);
            return localMatch?.status ? { ...sn, status: localMatch.status } : sn;
          }),
        }));
      } else {
        try {
          const res = await createWorkflowApi(payload);
          if (res) {
            const saved = res.workflow || res;
            loadedWorkflowIdRef.current = saved.id;
            setCurrentWorkflow(saved);
          }
        } catch {
          const res = await updateWorkflowApi(payload.id, payload);
          if (res) {
            const saved = res.workflow || res;
            loadedWorkflowIdRef.current = saved.id;
            setCurrentWorkflow(saved);
          }
        }
      }

      setSaveSuccess(true);
      setTimeout(() => setSaveSuccess(false), 2500);
    } catch (err) {
      console.error('Failed to save workflow:', err);
    } finally {
      setIsSaving(false);
    }
  };

  const handleResetCanvas = () => {
    const freshWf = createDefaultWorkflow();
    loadedWorkflowIdRef.current = freshWf.id;
    setCurrentWorkflow(freshWf);
    setSelectedNodeId(null);
    setFocusedAttachedTool(null);
    setExecutionState({
      isRunning: false,
      streamOutput: '',
      activeStep: null,
      completed: false,
      error: null,
      prompt: freshWf.nodes.find((n) => n.type === 'input')?.config?.default_query || '',
    });
    if (onNewWorkflow) {
      onNewWorkflow();
    }
  };

  return (
    <div
      style={{
        display: 'flex',
        flexDirection: 'column',
        height: '100%',
        width: '100%',
        background: 'var(--color-canvas)',
        position: 'relative',
        overflow: 'hidden',
      }}
    >
      {/* Top Studio Bar */}
      <div
        style={{
          height: '52px',
          background: 'var(--color-surface-white)',
          borderBottom: '1px solid var(--border-subtle)',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          padding: '0 20px',
          zIndex: 30,
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: '12px' }}>
          <div
            style={{
              width: '32px',
              height: '32px',
              borderRadius: '8px',
              background: '#0D3273',
              color: '#FFFFFF',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
            }}
          >
            <Cpu size={18} />
          </div>

          <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
            <input
              type="text"
              value={currentWorkflow.name}
              onChange={(e) => setCurrentWorkflow((prev) => ({ ...prev, name: e.target.value }))}
              placeholder="Workflow Name..."
              style={{
                fontSize: '1rem',
                fontWeight: 700,
                color: 'var(--text-primary)',
                border: 'none',
                outline: 'none',
                background: 'transparent',
                borderBottom: '1px dashed var(--border-subtle)',
                padding: '2px 4px',
                minWidth: '220px',
              }}
            />
            <span
              style={{
                fontSize: '0.68rem',
                fontWeight: 600,
                color: 'var(--text-tertiary)',
                background: 'var(--color-surface-subtle)',
                padding: '2px 6px',
                borderRadius: '6px',
              }}
            >
              {currentWorkflow.nodes.length} nodes
            </span>
          </div>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
          {onOpenHistory && (
            <button
              onClick={onOpenHistory}
              style={{
                padding: '6px 12px',
                borderRadius: '8px',
                background: 'var(--color-surface)',
                border: '1px solid var(--border-subtle)',
                color: 'var(--text-secondary)',
                fontSize: '0.78rem',
                fontWeight: 600,
                cursor: 'pointer',
                display: 'flex',
                alignItems: 'center',
                gap: '6px',
              }}
              title="Browse saved workflows"
            >
              <History size={14} />
              <span>Workflows</span>
            </button>
          )}

          <button
            onClick={handleResetCanvas}
            style={{
              padding: '6px 12px',
              borderRadius: '8px',
              background: 'var(--color-surface)',
              border: '1px solid var(--border-subtle)',
              color: 'var(--text-secondary)',
              fontSize: '0.78rem',
              fontWeight: 600,
              cursor: 'pointer',
              display: 'flex',
              alignItems: 'center',
              gap: '6px',
            }}
            title="Create clean workflow"
          >
            <Plus size={14} />
            <span>New</span>
          </button>

          <button
            onClick={() => setIsMermaidOpen(true)}
            style={{
              padding: '6px 12px',
              borderRadius: '8px',
              background: 'var(--color-surface)',
              border: '1px solid var(--border-subtle)',
              color: 'var(--text-secondary)',
              fontSize: '0.78rem',
              fontWeight: 600,
              cursor: 'pointer',
              display: 'flex',
              alignItems: 'center',
              gap: '6px',
            }}
            title="View Mermaid code modal"
          >
            <Code size={14} />
            <span>Mermaid</span>
          </button>

          <button
            onClick={() => handleSave()}
            disabled={isSaving}
            style={{
              padding: '6px 14px',
              borderRadius: '8px',
              background: saveSuccess ? 'rgba(22, 163, 74, 0.12)' : 'var(--color-surface)',
              border: saveSuccess ? '1px solid #16A34A' : '1px solid var(--border-subtle)',
              color: saveSuccess ? '#16A34A' : 'var(--text-primary)',
              fontSize: '0.78rem',
              fontWeight: 600,
              cursor: 'pointer',
              display: 'flex',
              alignItems: 'center',
              gap: '6px',
              transition: 'all 0.15s ease',
            }}
          >
            {saveSuccess ? <Check size={14} color="#16A34A" /> : <Save size={14} />}
            <span>{saveSuccess ? 'Saved!' : isSaving ? 'Saving...' : 'Save'}</span>
          </button>

          <button
            onClick={handleRunExecution}
            disabled={executionState.isRunning}
            className="pill-button-primary"
            style={{
              padding: '6px 16px',
              fontSize: '0.82rem',
              display: 'flex',
              alignItems: 'center',
              gap: '6px',
              opacity: executionState.isRunning ? 0.65 : 1,
            }}
          >
            <Play size={14} />
            <span>{executionState.isRunning ? 'Running...' : 'Run Workflow'}</span>
          </button>
        </div>
      </div>

      {/* Tool Palette Ribbon */}
      <ToolPaletteRibbon onAddNode={handleAddNode} />

      {/* Main Studio Workspace */}
      <div style={{ flex: 1, position: 'relative', overflow: 'hidden' }}>
        <WorkflowCanvas
          nodes={currentWorkflow.nodes}
          edges={currentWorkflow.edges}
          selectedNodeId={selectedNodeId}
          onSelectNode={(node) => {
            setSelectedNodeId(node?.id || null);
            setFocusedAttachedTool(null);
          }}
          onUpdateNodes={handleUpdateNodes}
          onUpdateEdges={handleUpdateEdges}
          onDeleteNode={handleDeleteNode}
          onDeleteEdge={handleDeleteEdge}
          onAddNode={handleAddNode}
          onAttachToolToAgent={handleAttachToolToAgent}
          onDetachToolFromAgent={handleDetachToolFromAgent}
          onSelectAttachedTool={handleSelectAttachedTool}
        />

        {/* Slide-over Output & Node Configuration Drawer */}
        <WorkflowNodeDrawer
          node={selectedNode}
          focusedAttachedTool={focusedAttachedTool}
          onFocusAttachedTool={setFocusedAttachedTool}
          onClose={() => {
            setSelectedNodeId(null);
            setFocusedAttachedTool(null);
          }}
          onUpdateConfig={handleUpdateConfig}
          onUpdateTitle={handleUpdateTitle}
          documents={documents}
          onUploadDocument={onUploadDocument}
          workflow={currentWorkflow}
          executionState={executionState}
          onPromptChange={handlePromptChange}
          onRunExecution={handleRunExecution}
          onExecuteInChat={onExecuteInChat}
        />
      </div>

      {/* Mermaid Diagram Modal */}
      <MermaidCodeModal
        isOpen={isMermaidOpen}
        onClose={() => setIsMermaidOpen(false)}
        workflowName={currentWorkflow.name}
        nodes={currentWorkflow.nodes}
        edges={currentWorkflow.edges}
      />
    </div>
  );
};
