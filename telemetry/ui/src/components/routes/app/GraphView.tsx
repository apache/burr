/*
 * Licensed to the Apache Software Foundation (ASF) under one
 * or more contributor license agreements.  See the NOTICE file
 * distributed with this work for additional information
 * regarding copyright ownership.  The ASF licenses this file
 * to you under the Apache License, Version 2.0 (the
 * "License"); you may not use this file except in compliance
 * with the License.  You may obtain a copy of the License at
 *
 *   http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing,
 * software distributed under the License is distributed on an
 * "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
 * KIND, either express or implied.  See the License for the
 * specific language governing permissions and limitations
 * under the License.
 */

import { ActionModel, ApplicationModel, Step } from '../../../api';

import dagre from 'dagre';
import React, { createContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import ReactFlow, {
  BaseEdge,
  Controls,
  EdgeProps,
  Handle,
  MarkerType,
  Position,
  ReactFlowProvider,
  getBezierPath,
  useNodes,
  useReactFlow
} from 'reactflow';

import 'reactflow/dist/style.css';
import { AppContext, backgroundColorsForIndex } from './AppView';
import { getActionStatus } from '../../../utils';
import { getSmartEdge } from '@tisoap/react-flow-smart-edge';
import {
  StateFieldAccess,
  StateFieldSelection,
  selectedFieldForApplication,
  stateFieldAccessByAction
} from './stateFieldHighlight';

const dagreOptions = {
  rankdir: 'TB', // Top to bottom layout (equivalent to ELK's UP direction)
  nodesep: 80, // Node separation (equivalent to elk.spacing.nodeNode)
  ranksep: 100, // Rank separation (equivalent to elk.layered.spacing.nodeNodeBetweenLayers)
  marginx: 20,
  marginy: 20
};

type NodeData = {
  label: string;
};

type NodeType = {
  id: string;
  type: string;
  data: NodeData;
  position: {
    x: number;
    y: number;
  };
};

type EdgeData = {
  from: string;
  to: string;
  condition: string;
};
type EdgeType = {
  id: string;
  source: string;
  target: string;
  markerEnd: {
    type: MarkerType;
    width: number;
    height: number;
  };
  data: EdgeData;
};

const ActionNode = (props: { data: NodeData }) => {
  const { setCurrentHoverAction } = React.useContext(AppContext);
  const {
    highlightedActions: previousActions,
    hoverAction,
    currentAction,
    hoveredActionName,
    selectedStateField,
    fieldAccessByAction,
    appId,
    partitionKey
  } = React.useContext(NodeStateProvider);
  const highlightedActions = [currentAction, ...(previousActions || [])].reverse();
  const name = props.data.label;
  const fieldAccess = fieldAccessByAction.get(name);
  const fieldClasses =
    fieldAccess === 'read-write'
      ? 'ring-4 ring-purple-500'
      : fieldAccess === 'read'
        ? 'ring-4 ring-dwdarkblue'
        : fieldAccess === 'write'
          ? 'ring-4 ring-dwred'
          : '';
  const indexOfAction = highlightedActions.findIndex(
    (step) => step?.step_start_log.action === name
  );
  const shouldHighlight = indexOfAction !== -1;
  const step = highlightedActions[indexOfAction];
  const isCurrentAction = currentAction?.step_start_log.action === name;
  const bgColor =
    isCurrentAction && step !== undefined
      ? backgroundColorsForIndex(0, getActionStatus(step))
      : shouldHighlight
        ? 'bg-gray-100'
        : '';
  const opacity =
    hoverAction?.step_start_log.action === name || hoveredActionName === name ? 'opacity-50' : '';
  const additionalClasses = isCurrentAction
    ? 'border-dwlightblue/50 text-white border-2'
    : shouldHighlight
      ? 'border-dwlightblue/50 border-2'
      : 'border-dwlightblue/20 border-2';
  return (
    <>
      <Handle type="target" position={Position.Top} />
      <div
        className={`${bgColor} ${opacity} ${additionalClasses} ${fieldClasses} text-xl font-sans p-4 rounded-md border`}
        onMouseEnter={() =>
          setCurrentHoverAction({
            actionName: name,
            appId,
            partitionKey
          })
        }
        onMouseLeave={() => setCurrentHoverAction(undefined)}
      >
        {name}
        {fieldAccess && (
          <div className="text-xs text-gray-800 bg-white rounded px-1 mt-1">
            {fieldAccess === 'read-write'
              ? 'Reads / writes'
              : fieldAccess === 'read'
                ? 'Reads'
                : 'Writes'}{' '}
            {selectedStateField}
          </div>
        )}
      </div>
      <Handle type="source" position={Position.Bottom} id="a" />
    </>
  );
};

const InputNode = (props: { data: NodeData }) => {
  return (
    <>
      <div className=" text-xl font-sans p-4 rounded-md  bg-white bg-opacity-0">
        {props.data.label}
      </div>
      <Handle type="source" position={Position.Bottom} id="a" className="w-0" />
    </>
  );
};
// Past this size, smart-edge A* pathfinding is too slow to run at all -- a 300-node graph
// never finishes its initial render. See https://github.com/apache/burr/issues/833
const SMART_EDGE_NODE_LIMIT = 100;

// TODO -- separate out into different edge types
export const ActionActionEdge = ({
  sourceX,
  sourceY,
  targetX,
  targetY,
  sourcePosition,
  targetPosition,
  markerEnd,
  data
}: EdgeProps) => {
  const nodes = useNodes();
  data = data as EdgeData;
  const { highlightedActions: previousActions, currentAction } =
    React.useContext(NodeStateProvider);
  const allActionsInPath = [...(previousActions || []), ...(currentAction ? [currentAction] : [])];
  const containsFrom = allActionsInPath.some(
    (action) => action.step_start_log.action === data.from
  );
  const containsTo = allActionsInPath.some((action) => action.step_start_log.action === data.to);
  const shouldHighlight = containsFrom && containsTo;
  // Memoized: highlight changes re-render every edge, and pathfinding must not rerun then.
  // See https://github.com/apache/burr/issues/833
  const edgePath = useMemo(() => {
    if (nodes.length <= SMART_EDGE_NODE_LIMIT) {
      const getSmartEdgeResponse = getSmartEdge({
        sourcePosition,
        targetPosition,
        sourceX,
        sourceY,
        targetX,
        targetY,
        nodes
      });
      if (getSmartEdgeResponse !== null) {
        return getSmartEdgeResponse.svgPathString;
      }
    }
    return getBezierPath({
      sourceX,
      sourceY,
      sourcePosition,
      targetX,
      targetY,
      targetPosition
    })[0];
  }, [nodes, sourceX, sourceY, targetX, targetY, sourcePosition, targetPosition]);

  const style = {
    markerColor: shouldHighlight ? 'black' : 'gray',
    strokeWidth: shouldHighlight ? 2 : 0.5
  };
  return (
    <>
      <BaseEdge path={edgePath} markerEnd={markerEnd} style={style} />
    </>
  );
};

const getLayoutedElements = (
  nodes: NodeType[],
  edges: EdgeType[],
  options: { [key: string]: string } = {}
) => {
  const isHorizontal = options?.['direction'] === 'LR';
  const direction = isHorizontal ? 'LR' : 'TB';

  // Fresh graph per layout -- a shared one accumulates stale nodes across applications
  const dagreGraph = new dagre.graphlib.Graph();
  dagreGraph.setDefaultEdgeLabel(() => ({}));
  dagreGraph.setGraph({
    ...dagreOptions,
    rankdir: direction
  });

  // Add nodes to dagre graph
  nodes.forEach((node) => {
    dagreGraph.setNode(node.id, {
      width: 150,
      height: 100
    });
  });

  // Add edges to dagre graph
  edges.forEach((edge) => {
    dagreGraph.setEdge(edge.source, edge.target);
  });

  // Calculate layout
  dagre.layout(dagreGraph);

  // Apply layout to nodes
  const layoutedNodes = nodes.map((node) => {
    const nodeWithPosition = dagreGraph.node(node.id);
    return {
      ...node,
      targetPosition: isHorizontal ? 'left' : 'top',
      sourcePosition: isHorizontal ? 'right' : 'bottom',
      position: {
        x: nodeWithPosition.x - 75, // Center the node (width/2)
        y: nodeWithPosition.y - 50 // Center the node (height/2)
      }
    };
  });

  // Apply layout to edges
  const layoutedEdges = edges.map((edge) => ({
    ...edge,
    markerEnd: { type: MarkerType.Arrow, width: 20, height: 20 }
  }));

  return Promise.resolve({
    nodes: layoutedNodes,
    edges: layoutedEdges
  });
};

const convertApplicationToGraph = (
  stateMachine: ApplicationModel,
  showInputs: boolean
): [NodeType[], EdgeType[]] => {
  const shouldDisplayInput = (input: string) => !input.startsWith('__');
  const inputUniqueID = (action: ActionModel, input: string) => `${action.name}:${input}`; // Currently they're distinct by name

  const allActionNodes = stateMachine.actions.map((action) => ({
    id: action.name,
    type: 'action',
    data: { label: action.name },
    position: { x: 0, y: 0 }
  }));
  // TODO -- consider displaying optional inputs
  const allInputNodes = stateMachine.actions.flatMap((action) =>
    (action.inputs || []).filter(shouldDisplayInput).map((input) => ({
      id: inputUniqueID(action, input),
      type: 'externalInput',
      data: { label: input },
      position: { x: 0, y: 0 }
    }))
  );
  const allInputTransitions = stateMachine.actions.flatMap((action) =>
    (action.inputs || []).filter(shouldDisplayInput).map((input) => ({
      id: `${action.name}:${input}-${action.name}`,
      source: inputUniqueID(action, input),
      target: action.name,
      markerEnd: { type: MarkerType.ArrowClosed, width: 20, height: 20 },
      data: { from: inputUniqueID(action, input), condition: input, to: action.name }
    }))
  );
  const allTransitionEdges = stateMachine.transitions.map((transition) => ({
    id: `${transition.from_}-${transition.to}`,
    source: transition.from_,
    target: transition.to,
    markerEnd: { type: MarkerType.ArrowClosed, width: 20, height: 20 },
    data: { from: transition.from_, to: transition.to, condition: transition.condition }
  }));
  return showInputs
    ? [
        [...allActionNodes, ...allInputNodes],
        [...allInputTransitions, ...allTransitionEdges]
      ]
    : [[...allActionNodes], [...allTransitionEdges]];
};

const nodeTypes = {
  action: ActionNode,
  externalInput: InputNode // if this is "input" it is reserved...
};

const edgeTypes = {
  default: ActionActionEdge
};

type NodeState = {
  highlightedActions: Step[] | undefined; // one for each highlighted action, in order from most recent to least recent
  hoverAction: Step | undefined; // the action currently being hovered over in the telemetry list
  currentAction: Step | undefined; // the action currently being viewed
  selectedStateField: string | undefined;
  fieldAccessByAction: Map<string, StateFieldAccess>;
  hoveredActionName: string | undefined; // graph-node hover, already scoped to this application
  appId: string;
  partitionKey: string | null;
};
const NodeStateProvider = createContext<NodeState>({
  highlightedActions: undefined,
  hoverAction: undefined,
  currentAction: undefined,
  selectedStateField: undefined,
  fieldAccessByAction: new Map(),
  hoveredActionName: undefined,
  appId: '',
  partitionKey: null
});

export const _Graph = (props: {
  stateMachine: ApplicationModel;
  currentAction: Step | undefined;
  previousActions: Step[] | undefined;
  hoverAction: Step | undefined;
  appId: string;
  partitionKey: string | null;
  selectedStateField?: StateFieldSelection;
  onClearStateField?: () => void;
}) => {
  const [showInputs, setShowInputs] = useState(true);
  const selectedStateField = selectedFieldForApplication(
    props.selectedStateField,
    props.appId,
    props.partitionKey
  );
  const fieldAccessByAction = useMemo(
    () => stateFieldAccessByAction(props.stateMachine.actions, selectedStateField),
    [props.stateMachine.actions, selectedStateField]
  );

  const [nodes, setNodes] = useState<NodeType[]>([]);
  const [edges, setEdges] = useState<EdgeType[]>([]);

  const { fitView } = useReactFlow();
  const { currentHoverAction, setCurrentHoverAction } = React.useContext(AppContext);
  const hoveredActionName =
    currentHoverAction?.appId === props.appId &&
    currentHoverAction.partitionKey === props.partitionKey
      ? currentHoverAction.actionName
      : undefined;
  const setCurrentHoverActionRef = useRef(setCurrentHoverAction);
  setCurrentHoverActionRef.current = setCurrentHoverAction;
  useEffect(() => {
    return () => {
      setCurrentHoverActionRef.current(undefined);
    };
  }, []);

  // Keyed on the rendered structure rather than object identity: refetches and focus
  // switches that don't change the graph must not trigger a full relayout.
  // See https://github.com/apache/burr/issues/833
  const structureKey = useMemo(() => {
    const [nextNodes, nextEdges] = convertApplicationToGraph(props.stateMachine, showInputs);
    return JSON.stringify([
      nextNodes.map((node) => [node.id, node.type]),
      nextEdges.map((edge) => [edge.source, edge.target, edge.data.condition])
    ]);
  }, [props.stateMachine, showInputs]);

  useLayoutEffect(() => {
    const [nextNodes, nextEdges] = convertApplicationToGraph(props.stateMachine, showInputs);

    getLayoutedElements(nextNodes, nextEdges, { direction: 'TB' }).then(
      ({ nodes: layoutedNodes, edges: layoutedEdges }) => {
        setNodes(layoutedNodes);
        setEdges(layoutedEdges);

        window.requestAnimationFrame(() => fitView());
      }
    );
    // showInputs is covered by structureKey: toggling it changes the rendered node ids
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [structureKey, fitView]);

  const nodeState = useMemo(
    () => ({
      highlightedActions: props.previousActions,
      hoverAction: props.hoverAction,
      currentAction: props.currentAction,
      hoveredActionName,
      selectedStateField,
      fieldAccessByAction,
      appId: props.appId,
      partitionKey: props.partitionKey
    }),
    [
      props.previousActions,
      props.hoverAction,
      props.currentAction,
      hoveredActionName,
      selectedStateField,
      fieldAccessByAction,
      props.appId,
      props.partitionKey
    ]
  );

  return (
    <NodeStateProvider.Provider value={nodeState}>
      <div className="h-full w-full relative">
        <label className="absolute top-2 left-2 z-10 bg-white p-2 rounded shadow">
          <input type="checkbox" checked={showInputs} onChange={() => setShowInputs(!showInputs)} />
          <span className="ml-2">Show Inputs</span>
        </label>

        {selectedStateField !== undefined && (
          <div className="absolute top-16 left-2 z-10 bg-white p-2 rounded shadow text-sm">
            <div className="flex gap-3 items-center">
              <span>
                State field: <strong>{selectedStateField}</strong>
              </span>
              <button type="button" className="nokey underline" onClick={props.onClearStateField}>
                Clear
              </button>
            </div>
            <div className="flex gap-3 mt-1 text-xs">
              <span className="text-dwdarkblue">Reads</span>
              <span className="text-dwred">Writes</span>
              <span className="text-purple-700">Reads / writes</span>
            </div>
          </div>
        )}
        <ReactFlow
          nodes={nodes}
          edges={edges}
          edgesUpdatable={false}
          nodesDraggable={false}
          nodeTypes={nodeTypes}
          edgeTypes={edgeTypes}
          fitView
          maxZoom={100}
          minZoom={0.1}
        />
        <Controls position="bottom-right" className=" relative" />
      </div>
    </NodeStateProvider.Provider>
  );
};

export const GraphView = (props: {
  stateMachine: ApplicationModel;
  currentAction: Step | undefined;
  highlightedActions: Step[] | undefined;
  hoverAction: Step | undefined;
  appId: string;
  partitionKey: string | null;
  selectedStateField?: StateFieldSelection;
  onClearStateField?: () => void;
}) => {
  const parentRef = useRef<HTMLDivElement | null>(null);
  const childRef = useRef<HTMLDivElement | null>(null);

  return (
    <div ref={parentRef} className="h-full w-full flex-1">
      <div ref={childRef} className="h-full w-full">
        <ReactFlowProvider>
          <_Graph
            stateMachine={props.stateMachine}
            currentAction={props.currentAction}
            previousActions={props.highlightedActions}
            hoverAction={props.hoverAction}
            appId={props.appId}
            partitionKey={props.partitionKey}
            selectedStateField={props.selectedStateField}
            onClearStateField={props.onClearStateField}
          />
        </ReactFlowProvider>
      </div>
    </div>
  );
};
