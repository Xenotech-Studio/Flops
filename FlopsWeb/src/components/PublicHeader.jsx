import { Link, NavLink } from 'react-router-dom';
import { useAuthContext } from '../userSystem/app/index.js';
import './PublicHeader.css';

export default function PublicHeader() {
  const { user } = useAuthContext();

  return (
    <header className="public-header">
      <div className="public-header-inner">
        <Link className="public-header-brand" to="/intro">Flops</Link>
        <nav className="public-header-nav" aria-label="产品导航">
          <NavLink className="public-header-link" to="/docs">文档</NavLink>
          <Link className="public-header-link" to="/download">下载</Link>
          <a className="public-header-link" href="https://flops-agent.xenotech.studio" target="_blank" rel="noreferrer">框架</a>
          <Link className="public-header-entry" to={user ? '/' : '/login'}>{user ? '进入应用' : '登录 / 进入'}</Link>
        </nav>
      </div>
    </header>
  );
}
