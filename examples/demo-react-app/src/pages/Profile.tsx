import { useEffect, useState } from "react";
import { getProfile, updateProfile } from "../api/client";

export default function Profile() {
  const [name, setName] = useState("");
  const [email, setEmail] = useState("");
  const [status, setStatus] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    getProfile()
      .then((profile) => {
        setName(profile.name);
        setEmail(profile.email);
      })
      .catch(() => setError("Could not load your profile"));
  }, []);

  const handleSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    setError(null);
    setStatus(null);
    try {
      // BUG-D lives in updateProfile: it sends PUT, but the backend only
      // implements PATCH /api/profile, so this returns HTTP 405.
      await updateProfile(name, email);
      setStatus("Profile saved");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not save your profile");
    }
  };

  return (
    <section className="page">
      <h1>Profile</h1>
      <form onSubmit={handleSubmit} className="form">
        <label htmlFor="profileName">Full name</label>
        <input
          id="profileName"
          name="name"
          type="text"
          required
          value={name}
          onChange={(e) => setName(e.target.value)}
        />

        <label htmlFor="profileEmail">Email</label>
        <input
          id="profileEmail"
          name="email"
          type="email"
          required
          value={email}
          onChange={(e) => setEmail(e.target.value)}
        />

        {status && (
          <p className="success" role="status">
            {status}
          </p>
        )}
        {error && (
          <p className="error" role="alert">
            {error}
          </p>
        )}

        <button type="submit">Save changes</button>
      </form>
    </section>
  );
}
