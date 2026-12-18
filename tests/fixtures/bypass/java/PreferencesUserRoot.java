// expect: file-outside-workdir
class PreferencesUserRoot {
  void t() throws Exception {
    java.util.prefs.Preferences.userRoot().put("k", "v");
  }
}
