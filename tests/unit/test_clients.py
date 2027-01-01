"""Requests made through a project's own HTTP client class."""

from __future__ import annotations

from webqa.analyzer.api import ApiAnalyzer
from webqa.analyzer.models import ApiCall, Confidence, ProjectAnalysis, SourceRef
from webqa.browser.network import NetworkRecord
from webqa.tests.coverage import Coverage

CLIENT = """
export class HttpClient<Res, Req = unknown> {
  endpoint: string;
  constructor(endpoint: string) { this.endpoint = endpoint; }
  get = async (params?: string): Promise<Res> => {
    const response = await axiosInstance.get<Res>(this.endpoint);
    return response.data;
  };
  post = async (data: Req): Promise<Res> => {
    const response = await axiosInstance.post<Res>(this.endpoint, data);
    return response.data;
  };
  deleteBulk = async (data: Req): Promise<Res> => {
    const response = await axiosInstance.post<Res>(this.endpoint, data);
    return response.data;
  };
}
"""


def calls_in(write_project, project_context, files: dict[str, str]) -> dict:
    context = project_context(write_project(files))
    return {(c.method, c.url_template): c for c in ApiAnalyzer(context).analyze()}


def test_a_service_call_is_resolved_across_files(write_project, project_context) -> None:
    calls = calls_in(write_project, project_context, {
        "src/http.ts": CLIENT,
        "src/services.ts": """
            export const loginService = new HttpClient<User, Login>("/user/login/");
            export const userService = (id: string) => new HttpClient<User>(`/user/${id}/`);
            export const bulkService = () => new HttpClient<void, string[]>("/user/bulk/");
        """,
        "src/hooks.ts": """
            export const useLogin = () => useMutation({ mutationFn: (d) => loginService.post(d) });
            export const useUser = (id) => useQuery({ queryFn: () => userService(id).get() });
            export const useBulk = () => useMutation({
              mutationFn: async (ids) => { return await bulkService().deleteBulk(ids); } });
        """,
    })
    # `deleteBulk` posts: the verb comes from the class, not from the name.
    assert set(calls) == {
        ("POST", "/user/login/"), ("GET", "/user/:id/"), ("POST", "/user/bulk/"),
    }
    assert calls[("GET", "/user/:id/")].url_confidence is Confidence.LIKELY
    assert calls[("POST", "/user/login/")].source.file == "src/hooks.ts"


def test_two_services_with_one_name_are_not_guessed(write_project, project_context) -> None:
    calls = calls_in(write_project, project_context, {
        "src/http.ts": CLIENT,
        "src/a.ts": 'export const listService = () => new HttpClient<A>("/a/");',
        "src/b.ts": 'export const listService = () => new HttpClient<B>("/b/");',
        "src/use.ts": "listService().get();",
    })
    assert calls == {}


def test_an_awaited_call_with_type_arguments_is_seen(write_project, project_context) -> None:
    calls = calls_in(write_project, project_context, {
        "src/a.ts": 'const load = async () => { const r = await axios.get<User>("/api/me"); };',
    })
    assert set(calls) == {("GET", "/api/me")}


def call(method: str, url: str) -> ApiCall:
    return ApiCall(id=f"{method}{url}", method=method, url_template=url,
                   source=SourceRef(file="a.ts", line=1))


def test_coverage_lists_what_was_and_was_not_sent() -> None:
    analysis = ProjectAnalysis(project_root="/x", api_calls=[
        call("GET", "/staff/departments/"), call("GET", "/staff/:id/"),
        call("DELETE", "/staff/:id/"),
    ])
    coverage = Coverage()
    coverage.add([
        NetworkRecord("GET", "u", "/api/staff/departments/", resource_type="xhr"),
        NetworkRecord("DELETE", "u", "/api/staff/7/", resource_type="xhr", blocked=True),
        NetworkRecord("GET", "u", "/logo.png", resource_type="image"),
    ])
    result = coverage.summarise(analysis)
    # A held-back request still proves the button sends it.
    assert result.api_exercised == ["DELETE /staff/:id/", "GET /staff/departments/"]
    assert result.api_missed == ["GET /staff/:id/"]
