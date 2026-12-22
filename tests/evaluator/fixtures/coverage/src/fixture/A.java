package fixture;

public class A {
    public int first(int value) {
        int doubled = value * 2;
        return doubled + 1;
    }

    public String second(int value) {
        if (value > 0) {
            return "positive";
        }
        return "not positive";
    }
}
