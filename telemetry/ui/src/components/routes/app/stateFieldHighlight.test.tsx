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

import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, test, vi } from 'vitest';
import { useState } from 'react';
import { useKeyPress } from 'reactflow';
import { ActionModel } from '../../../api';
import { ActionView } from './ActionView';
import { selectedFieldForApplication, stateFieldAccessByAction } from './stateFieldHighlight';

afterEach(cleanup);

const actions: ActionModel[] = [
  { name: 'produce', reads: [], writes: ['prompt'], code: '' },
  { name: 'consume', reads: ['prompt'], writes: ['answer'], code: '' },
  { name: 'refine', reads: ['prompt'], writes: ['prompt'], code: '' },
  { name: 'unrelated', reads: ['other'], writes: [], inputs: ['prompt'], code: '' }
];

test('a state field links its readers, writers and actions that do both', () => {
  expect(stateFieldAccessByAction(actions, 'prompt')).toEqual(
    new Map([
      ['produce', 'write'],
      ['consume', 'read'],
      ['refine', 'read-write']
    ])
  );
  expect(stateFieldAccessByAction(actions, 'answer')).toEqual(new Map([['consume', 'write']]));
  expect(stateFieldAccessByAction(actions, 'missing')).toEqual(new Map());
});

test('clearing the selection leaves all actions unhighlighted', () => {
  expect(stateFieldAccessByAction(actions, undefined)).toEqual(new Map());
});

test('field names are matched exactly, including empty field names', () => {
  const action = { name: 'read', reads: ['', 'Prompt'], writes: [], code: '' };
  expect(stateFieldAccessByAction([action], '')).toEqual(new Map([['read', 'read']]));
  expect(stateFieldAccessByAction([action], 'prompt')).toEqual(new Map());
});

test('selections do not cross applications or partitions', () => {
  const selection = { field: 'prompt', appId: 'app', partitionKey: null };
  expect(selectedFieldForApplication(selection, 'app', null)).toBe('prompt');
  expect(selectedFieldForApplication(selection, 'other', null)).toBeUndefined();
  expect(selectedFieldForApplication(selection, 'app', 'partition')).toBeUndefined();
  expect(
    selectedFieldForApplication({ ...selection, partitionKey: '' }, 'app', null)
  ).toBeUndefined();
  expect(selectedFieldForApplication(undefined, 'app', null)).toBeUndefined();
});

test('read and write fields can be selected and toggled off with buttons', () => {
  const View = () => {
    const [field, selectField] = useState<string>();
    return (
      <ActionView
        currentAction={actions[1]}
        selectedStateField={field}
        onSelectStateField={selectField}
      />
    );
  };
  render(<View />);
  const read = screen.getByRole('button', { name: 'Reads prompt: highlight related actions' });
  const write = screen.getByRole('button', { name: 'Writes answer: highlight related actions' });
  expect(read.getAttribute('aria-pressed')).toBe('false');
  fireEvent.click(read);
  expect(read.getAttribute('aria-pressed')).toBe('true');
  fireEvent.click(write);
  expect(read.getAttribute('aria-pressed')).toBe('false');
  expect(write.getAttribute('aria-pressed')).toBe('true');
  fireEvent.click(write);
  expect(write.getAttribute('aria-pressed')).toBe('false');
});

test('both appearances of a read-write field reflect the same selection', () => {
  const onSelect = vi.fn();
  render(
    <ActionView
      currentAction={actions[2]}
      selectedStateField="prompt"
      onSelectStateField={onSelect}
    />
  );
  const fields = screen.getAllByRole('button');
  expect(fields).toHaveLength(2);
  fields.forEach((field) => expect(field.getAttribute('aria-pressed')).toBe('true'));
  fireEvent.click(fields[0]);
  expect(onSelect).toHaveBeenCalledWith(undefined);
});

test('graph pan shortcuts leave Space available to state field buttons', () => {
  const View = () => {
    const panning = useKeyPress('Space');
    return (
      <>
        <output aria-label="Graph panning">{String(panning)}</output>
        <ActionView currentAction={actions[1]} onSelectStateField={vi.fn()} />
      </>
    );
  };
  render(<View />);
  const space = { key: ' ', code: 'Space' };
  const panning = screen.getByLabelText('Graph panning');

  // Keep Space-to-pan working outside the field controls.
  expect(fireEvent.keyDown(document.body, space)).toBe(false);
  expect(panning.textContent).toBe('true');
  fireEvent.keyUp(document.body, space);
  expect(panning.textContent).toBe('false');

  screen.getAllByRole('button').forEach((button) => {
    button.focus();
    expect(fireEvent.keyDown(button, space)).toBe(true);
    expect(panning.textContent).toBe('false');
    fireEvent.keyUp(button, space);
  });
});
