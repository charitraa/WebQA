import { Link } from "react-router-dom";

export default function NotFound() {
  return (
    <section className="page">
      <h1>Page not found</h1>
      <p>That page does not exist.</p>
      <Link to="/">Go home</Link>
    </section>
  );
}
