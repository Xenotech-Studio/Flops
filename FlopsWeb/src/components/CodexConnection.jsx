import OAuthConnectionDialog from './OAuthConnectionDialog.jsx';

export default function CodexConnection({ open, ...props }) {
  return open ? <OAuthConnectionDialog provider="codex" {...props} /> : null;
}
