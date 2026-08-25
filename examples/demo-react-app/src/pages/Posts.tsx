import { useEffect, useState } from "react";
import { createPost, deletePost, listPosts } from "../api/client";
import type { Post } from "../api/client";
import PostCard from "../components/PostCard";

export default function Posts() {
  const [posts, setPosts] = useState<Post[]>([]);
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<number | null>(null);

  const load = async () => {
    try {
      setPosts(await listPosts());
    } catch {
      setError("Could not load posts");
    }
  };

  useEffect(() => {
    load();
  }, []);

  const handleCreate = async (event: React.FormEvent) => {
    event.preventDefault();
    setError(null);
    try {
      await createPost(title, body);
      setTitle("");
      setBody("");
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not create the post");
    }
  };

  // BUG-F: `selectedPost` does not exist, so clicking Delete throws a
  // ReferenceError before the API is ever called and nothing is removed.
  const handleDelete = async (id: number) => {
    setBusyId(id);
    try {
      // @ts-expect-error intentional bug for WebQA to find
      await deletePost(selectedPost.id);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not delete the post");
    } finally {
      setBusyId(null);
    }
  };

  return (
    <section className="page">
      <h1>Posts</h1>

      <form onSubmit={handleCreate} className="form">
        <label htmlFor="postTitle">Title</label>
        <input
          id="postTitle"
          name="title"
          type="text"
          required
          maxLength={80}
          value={title}
          onChange={(e) => setTitle(e.target.value)}
        />

        <label htmlFor="postBody">Body</label>
        <textarea
          id="postBody"
          name="body"
          required
          value={body}
          onChange={(e) => setBody(e.target.value)}
        />

        {error && (
          <p className="error" role="alert">
            {error}
          </p>
        )}

        <button type="submit">Create post</button>
      </form>

      <div className="post-list">
        {posts.map((post) => (
          <PostCard key={post.id} post={post} onDelete={handleDelete} busy={busyId === post.id} />
        ))}
      </div>
    </section>
  );
}
