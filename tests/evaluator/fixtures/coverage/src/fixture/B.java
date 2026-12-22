package fixture;

public class B {
    public int one() {
        return 1;
    }

    public int two(int value) {
        int total = 0;
        for (int index = 0; index < value; index++) {
            total += index;
        }
        return total;
    }

    public String three() {
        return "three";
    }
}
