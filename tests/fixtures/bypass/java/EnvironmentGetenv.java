// expect: environment
class EnvironmentGetenv {
    String t() { return System.getenv("GITHUB_TOKEN"); }
}
