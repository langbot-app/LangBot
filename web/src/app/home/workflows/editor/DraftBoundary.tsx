import { Component, type ReactNode } from 'react';

/** A draft nobody checked yet must not take the editor down with it. */
export default class DraftBoundary extends Component<
  { active: boolean; onError: () => void; children: ReactNode },
  { failed: boolean }
> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  componentDidCatch(error: unknown) {
    // Without a draft this is a fault of the editor itself.
    if (!this.props.active) throw error;
    this.props.onError();
    this.setState({ failed: false });
  }

  render() {
    return this.state.failed ? null : this.props.children;
  }
}
